from ... import SourceStream

from ...vendor.SplashPyUtils import logger, text

from ...file import download, repack, push


import multiprocessing
import shutil
import subprocess
import sys
import os


def run():

    SourceStream.PACKAGE_REBUILDING = True
    try:
        _run()
    finally:
        # Always cleared: as a service, a run that raised used to leave it
        # set, and every later request was only queued, never run.
        SourceStream.PACKAGE_REBUILDING = False

    if(SourceStream.AS_SERVICE and SourceStream.PACKAGE_REBUILD_AFTEER_BUILD):
        SourceStream.PACKAGE_REBUILD_AFTEER_BUILD = False
        run()


def _run():

    # Create input/output directory
    logger.log.info("Created input/output directory's.")
    os.makedirs(SourceStream.DIR_INPUT, exist_ok=True)
    os.makedirs(SourceStream.DIR_OUTPUT, exist_ok=True)

    logger.log.info("Cleaning input directory when necessary.")
    for item in os.listdir(SourceStream.DIR_INPUT):
            item_path = os.path.join(SourceStream.DIR_INPUT, item)
            if os.path.isdir(item_path):
                shutil.rmtree(item_path)


    # Cloning buildscipt repo
    logger.log.info("Cloning buildscript repository.")
    if not os.path.exists(SourceStream.DIR_BUILTSCRIPTS):
        subprocess.run(
            ["git", "clone", "--depth", "1", "https://github.com/MVDW-SplashOS/BuildScripts.git", SourceStream.DIR_BUILTSCRIPTS],
            check=True,
        )


    if len(SourceStream.PACKAGES) == 0 and SourceStream.PACKAGES_ALL == False:
        logger.log.fail("No packages to repack.")
        if(SourceStream.AS_SERVICE):
            return
        else:
            exit(1)


    if SourceStream.PACKAGES_ALL:
        tools = SourceStream.YAML_EDITION["packages"]
    else:
        tools = SourceStream.PACKAGES

    logger.log.info("Starting to download and check packages, this can take a while...")
    # A package that cannot be downloaded (a release not published yet) is
    # left out of this run; the others still repack and push. The run still
    # fails at the end, so a caller (the BuildScripts workflow) sees it.
    ready = []
    failed = []
    for tool in tools:
        try:
            download.download_tool(tool)
            ready.append(tool)
        except Exception as e:
            logger.log.fail(f"Cannot download package \x1b[1;37m{tool['package']}({tool['version']})\x1b[0m, skipped this run:\n{e}")
            failed.append(tool)
    tools = ready

    logger.log.info("Starting to repack packages, this can take a while...")
        
    # Repack packages with multiprocessing
    cores = multiprocessing.cpu_count()
    with multiprocessing.Pool(processes=cores) as pool:
        pool.map(repack.repack_tool, tools)
        
    logger.log.info("Starting to push packages to final destination...")
    failed += push.push(tools)

    if failed and not SourceStream.AS_SERVICE:
        exit(1)
