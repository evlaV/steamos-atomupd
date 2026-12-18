# SPDX-License-Identifier: LGPL-2.1+
#
# Copyright © 2018-2026 Collabora Ltd
#
# This package is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation; either
# version 2.1 of the License, or (at your option) any later version.
#
# This package is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this package.  If not, see
# <http://www.gnu.org/licenses/>.

# This script doesn't serve json live it only writes static json
# files to disk for serving with some other web server, etc.

import argparse
import configparser
import contextlib
from collections import defaultdict, deque
import fcntl
import json
import logging
import os
import subprocess
import sys
from difflib import ndiff
from pathlib import Path
from typing import DefaultDict, Deque

from holoatomupd.image import Image
from holoatomupd.log_utils import DedupFilter, WarningCollectorHandler
from holoatomupd.imagepool import ImagePool
from holoatomupd.update import UpdateCandidate, UpdateType, UpdatePath

logging.basicConfig(format='%(levelname)s:%(filename)s:%(lineno)s: %(message)s')
log = logging.getLogger(__name__)
log.addFilter(DedupFilter())

warning_collector = WarningCollectorHandler()
logging.getLogger(__package__).addHandler(warning_collector)

# Please keep this in sync with atomupd-daemon
REMOTE_INFO_FILE = "remote-info.conf"
# Please keep this in sync with atomupd-daemon
BUILDS_LIST = "builds.json"
# Please keep this in sync with atomupd-daemon
BUILDS_OOBE_LIST = "builds_oobe.json"


@contextlib.contextmanager
def lockpathfile(filepath):
    """ Create a fcntl lock for the given file if possible."""
    with os.fdopen(
        os.open(filepath, os.O_RDWR | os.O_CREAT | os.O_TRUNC, mode=0o666),
        mode="r+",
        buffering=1,
        encoding="utf-8",
        newline="",
    ) as f:
        try:
            fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        pid = os.getpid()
        f.write(f"{pid}\n")
        yield True
        fcntl.lockf(f, fcntl.LOCK_UN)
        try:
            os.unlink(filepath)
        except OSError:
            pass


class UpdateParser:
    """Image pool with static update JSON files"""

    dry_run_dir: Path | None

    def __init__(self, args=None):
        super().__init__()

        # Arguments

        parser = argparse.ArgumentParser(description="Holo Update Server")
        parser.add_argument('-c', '--config', metavar='FILE', required=True,
                            help="configuration file")
        parser.add_argument('--dry-run', metavar='DIR', type=Path,
                            help="generate fresh metadata into DIR, then print the diff against cwd")

        log_group = parser.add_mutually_exclusive_group()
        log_group.add_argument('-d', '--debug', action='store_const', dest='loglevel',
                               const=logging.DEBUG, default=logging.WARNING,
                               help="show debug messages")
        log_group.add_argument('-v', '--verbose', action='store_const', dest='loglevel',
                               const=logging.INFO,
                               help="be more verbose")

        args = parser.parse_args(args)
        logging.getLogger().setLevel(args.loglevel)

        self.dry_run_dir = None
        if args.dry_run is not None:
            dry_run_dir = Path(args.dry_run).resolve()
            cwd = Path.cwd().resolve()
            if dry_run_dir.is_relative_to(cwd):
                raise RuntimeError(f"--dry-run directory '{dry_run_dir}' can't be inside cwd")
            if dry_run_dir.exists():
                if not dry_run_dir.is_dir():
                    raise RuntimeError(f"--dry-run path '{dry_run_dir}' is not a directory")
                if any(dry_run_dir.iterdir()):
                    raise RuntimeError(f"--dry-run directory '{dry_run_dir}' must be empty")
            self.dry_run_dir = dry_run_dir

        # Config file

        log.debug("Parsing config from file: %s", args.config)

        config = configparser.ConfigParser()

        with open(args.config, 'r', encoding='utf-8') as f:
            config.read_file(f)

        # Create image pool
        # Will sys.exit if invalid
        ImagePool.validate_config(config)

        self.config = config
        image_pool = ImagePool(config)
        self.image_pool = image_pool
        log.info("--- Image Pool ---")
        log.info(self.image_pool)
        log.info("------------------")

    def _write_update_json(self, image_update: UpdateCandidate, requested_branch: str,
                           json_path: Path, update_jsons: set[Path],
                           update_type=UpdateType.standard, estimate_download_size=False) -> None:
        """Get the available updates and write them in a JSON"""

        image = image_update.image
        update_path = Path(image_update.update_path)

        if json_path in update_jsons:
            log.debug('"%s" has been already written, skipping...', json_path)
            return

        update_jsons.add(json_path)

        update = self.image_pool.get_updates(image, update_path, requested_branch, update_type, False)
        update_dict = update.to_dict() if update else {}

        old_lines: list[str] = []

        if json_path.is_file():
            with open(json_path, 'r', encoding='utf-8') as old:
                old_data = json.load(old)
                if old_data:
                    # Compare the existing (old) data with the new update
                    # In order to do the comparison we need to filter out the estimated download size,
                    # because at this stage we didn't calculate it yet.
                    try:
                        old_update = UpdatePath.from_dict(old_data)
                        for candidate in old_update.candidates:
                            candidate.image.estimated_size = 0

                        old_data = old_update.to_dict()
                    except KeyError as e:
                        # If we can't parse the existing (old) json data, we log a warning and
                        # just replace it with the new data
                        log.warning('Unable to parse old update data %s: %s', json_path, e)

                if old_data == update_dict:
                    log.debug('"%s" has not changed, skipping...', json_path)
                    return

                if log.level <= logging.INFO:
                    old.seek(0)
                    old_lines = old.readlines()
        else:
            json_path.parent.mkdir(parents=True, exist_ok=True)

        if estimate_download_size:
            # If we need to estimate the download size, re-get the available updates with that option enabled
            update = self.image_pool.get_updates(image, update_path, requested_branch, update_type,
                                                 estimate_download_size)
            update_dict = update.to_dict() if update else {}

        update_json = json.dumps(update_dict, sort_keys=True, indent=4)

        if old_lines:
            # We have this only if the old JSON file changed, and also the logging level is at least INFO
            new_lines = update_json.splitlines(keepends=True)
            ndiff_out = ndiff(old_lines, new_lines)
            differences = [li for li in ndiff_out if li[0] != ' ']
            log.info('Replacing "%s":\n%s', json_path, ''.join(differences))

        with open(json_path, 'w', encoding='utf-8') as file:
            file.write(update_json)

    def _write_remote_info_config(self, remote_info_written: set[Path], image: Image):
        remote_info = Path(image.get_update_path(fallback=True)).parent / REMOTE_INFO_FILE

        # Do not write these same files over and over again
        if remote_info not in remote_info_written:
            config = configparser.ConfigParser()
            # Prevent entries to be converted to lower-case
            # `type: ignore` is to workaround mypy bug https://github.com/python/mypy/issues/708
            config.optionxform = str  # type: ignore

            remote_info_written.add(remote_info)

            known_variants = self.image_pool.remote_info_config_variants.get(image.arch, [])
            known_variants_without_eols = known_variants.copy()
            known_branches = self.image_pool.remote_info_config_branches.get(image.arch, [])

            # Remove all EOLs variants.
            # The only exception is for remote-info.conf files for EOL variants. In those cases we don't want to
            # suddenly remove the primary variant from the options list.
            for eol_variant in self.image_pool.variants_eol.keys():
                if image.variant == eol_variant:
                    continue
                if eol_variant in known_variants_without_eols:
                    known_variants_without_eols.remove(eol_variant)

            config['Server'] = {
                'Variants': ';'.join(known_variants_without_eols),
                'Branches': ';'.join(known_branches),
            }

            remote_info.parent.mkdir(parents=True, exist_ok=True)
            with open(remote_info, 'w', encoding='utf-8') as file:
                config.write(file)

    @staticmethod
    def _warn_json_leftovers(update_jsons: set[Path]) -> None:
        """Warn about any eventual JSON leftovers from images that are not available anymore

        The leftovers are only checked in the various `/product/arch/version/variant`
        handled by this static server instance.
        """

        evaluated_directories: set[Path] = set()

        for update_json in update_jsons:
            if update_json.parent in evaluated_directories:
                continue

            evaluated_directories.add(update_json.parent)

            for file in update_json.parent.glob('*.json'):
                if file in update_jsons:
                    continue
                log.warning('"%s" is likely a leftover, probably from a removed image!\n'
                            'This should be either manually removed (is that what you want?) or the deleted '
                            'image\'s JSON manifest should be reinstated with the "skip" option set', file)

    def parse_all(self) -> int:
        """Create file structure as needed based on known images"""

        image_updates = self.image_pool.get_image_updates_found()
        supported_branches = self.image_pool.get_supported_branches()
        update_jsons: set[Path] = set()
        # This is the list of update JSONs with invalid/unknown buildid, where the variant.json
        # will be written up one level, compared to the usual directory
        fallback_update_jsons: set[Path] = set()
        # List of update JSONs that point to the penultimate images available.
        # The ${variant}.second_last.json will be written up one level, compared to the usual
        # directory
        second_last_update_jsons: set[Path] = set()
        # List of remote-info.conf file that have been already written
        remote_info_written: set[Path] = set()
        builds_jsons_to_process: DefaultDict[Path, Deque[dict]] = defaultdict(deque)

        # Number of images for which we should pre-estimate the download size.
        # This is an arbitrary number chosen to be not big enough to slow down the static
        # server execution needlessly. At the current release rate, this should cover
        # 1 year of updates. If a client has a base image so old that wasn't
        # included in the server pre-estimation, it will perform an estimation itself,
        # which usually takes up to 10 seconds to complete.
        index_cutoff = 150

        image_updates.sort(key=lambda x: x.image, reverse=True)

        for index, image_update in enumerate(image_updates):
            image = image_update.image

            # If this is a checkpoint, we include the estimated download size regardless of how old
            # it is, because it's likely a considerable amount of devices will pass through this one.
            estimate_download_size = index < index_cutoff or image.is_checkpoint()

            if self.image_pool.generate_remote_info_config(image.arch):
                self._write_remote_info_config(remote_info_written, image)

            if (image.oobe or not image.skip) and not image.shadow_checkpoint:
                # If this image is marked as "skip", or it is a shadow checkpoint, we don't write it in the
                # builds JSON list. OOBE images are listed in a separate builds JSON, even if they are marked
                # as "skip", so that clients that don't know about OOBE images never propose them.

                builds_list = BUILDS_OOBE_LIST if image.oobe else BUILDS_LIST
                builds_json = Path(f"{image.release}/{image.product}/{image.arch}/{image.variant}/{builds_list}")
                build_info: dict[str, str | int] = {
                    "version": image.get_version_str(),
                    "buildid": str(image.buildid),
                    "branch": image.branch,
                    "update_path": image_update.update_path,
                    "chunks_store_path": image_update.chunks_path,
                }
                if image.is_checkpoint():
                    build_info["introduces_checkpoint"] = image.introduces_checkpoint
                if image.requires_checkpoint > 0:
                    build_info["requires_checkpoint"] = image.requires_checkpoint

                # Prepend items to create a list from oldest to newest
                builds_jsons_to_process[builds_json].appendleft(build_info)

            log.info('Generating info for image %s - %s - %s', image.variant, image.buildid, image.get_version_str())

            if image.legacy_variant:
                # If we have an image in our supported pool that has the legacy variant, we also
                # need to ensure to generate meta JSON files for its default branch.
                # For example, if we have `steamdeck-oobe` listed under the VariantsEOL, we still
                # want to generate the meta JSON file for `steamdeck-oobe`, even if `oobe` is not
                # explicitly added to the supported branches.
                _, legacy_branch = image.convert_from_legacy_variant(image.legacy_variant)
            else:
                legacy_branch = None

            extra_branches = [legacy_branch] if legacy_branch and legacy_branch not in supported_branches else []

            for requested_branch in supported_branches + extra_branches:
                json_path = Path(image.get_update_path(requested_branch))
                json_path_fallback = Path(image.get_update_path(requested_branch, fallback=True))
                json_path_second_last = Path(image.get_update_path(requested_branch, second_last=True))

                if image.shadow_checkpoint:
                    if json_path.exists():
                        log.error("We have a meta JSON file for the shadow checkpoint '%s'.\n"
                                  "Are you trying to convert a regular image into a shadow checkpoint?\n"
                                  "This is not allowed! Shadow checkpoints are special images.", image)
                        return 1

                    # Shadow checkpoints are not real images.
                    # It is not possible for users to be running them.
                    continue

                self._write_update_json(image_update, requested_branch, json_path, update_jsons,
                                        UpdateType.standard, estimate_download_size)

                # Skip the download size estimation for the generic fallbacks, because we have no
                # way of knowing what's the base image the client is using.
                self._write_update_json(image_update, requested_branch, json_path_fallback,
                                        fallback_update_jsons, UpdateType.unexpected_buildid)
                self._write_update_json(image_update, requested_branch, json_path_second_last,
                                        second_last_update_jsons, UpdateType.second_last)

        for builds_json_path, content in builds_jsons_to_process.items():
            if not builds_json_path.parent.exists():
                log.info('"%s" doesn\'t exist, likely because all images are using the legacy variant',
                         builds_json_path)
                continue

            with open(builds_json_path, 'w', encoding='utf-8') as f:
                # Write a more compact JSON, with one element per line
                f.write("[\n")
                for i, img in enumerate(content):
                    f.write("    " + json.dumps(img))
                    if i < len(content) - 1:
                        f.write(",")
                    f.write("\n")
                f.write("]\n")

        # Pass the canonical update JSONs, because we want to check for leftovers only inside
        # the `/product/arch/version/variant` directories we are actually handling with this
        # server instance
        self._warn_json_leftovers(update_jsons)

        return 0


def diff_meta_dirs(reference_dir: Path, output_dir: Path) -> int:
    """Print a diff between the reference metadata directory and the dry-run output"""
    proc = subprocess.run(
        ['diff', '-ru', '--exclude', '.lockfile.lock', '--exclude', '*updated.txt',
         str(reference_dir), str(output_dir)],
        check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors='replace')
    if proc.returncode not in (0, 1):
        log.error("==== diff failed (%d):\n%s", proc.returncode, proc.stdout)
        return 1

    print(f"\n==== Dry-run metadata generated in: {output_dir}", flush=True)
    if proc.stdout:
        print(f"==== Diff between '{reference_dir}' and '{output_dir}':", flush=True)
        print(proc.stdout, end='', flush=True)
    else:
        print(f"==== No differences found between '{reference_dir}' and '{output_dir}'", flush=True)
    return 0


def print_warns_summary() -> None:
    """Print again all the collected warnings"""

    if warning_collector.messages:
        print("\n==== Warnings summary:", *warning_collector.messages, sep="\n", file=sys.stderr)


def main(args=None):
    """"Creates the image pool with static update JSON files"""

    # Run once to parse any new images
    try:
        server = UpdateParser(args)
    except RuntimeError as re:
        log.error(re)
        print_warns_summary()
        sys.exit(1)

    old_cwd = Path.cwd()
    if server.dry_run_dir is not None:
        server.dry_run_dir.mkdir(parents=True, exist_ok=True)
        os.chdir(server.dry_run_dir)

    # Lock the target metadata directory so multiple staticserver instances don't write
    # to it concurrently.
    lock_path = os.path.join(os.getcwd(), ".lockfile.lock")
    with lockpathfile(lock_path) as lockstatus:
        if not lockstatus:
            log.warning("==== Another instance of staticserver is writing into this meta path, aborting.")
            print_warns_summary()
            sys.exit(1)

        log.info("==== Created lock file at: %s", lock_path)
        exit_code = server.parse_all()

        if server.dry_run_dir is not None:
            if exit_code == 0:
                exit_code = diff_meta_dirs(old_cwd, server.dry_run_dir)
            if exit_code != 0:
                log.error("==== Dry-run failed, the metadata generated so far is in: %s", server.dry_run_dir)

        print_warns_summary()

        if exit_code != 0:
            sys.exit(exit_code)

        return exit_code
