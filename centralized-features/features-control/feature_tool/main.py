# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

#!/usr/bin/python
import os
import sys
from argparse import ArgumentParser
from pathlib import Path
from stitch_parser import parse_and_stitch, dump_centralized_file, merge_overlays
import central_feature_tool_constants as constants
from incremental_build import incremental_build, dump_hash, save_artifact_snapshot
from validator import QtiFeatureValidator
from generator import QtiFeatureGenerator
from common_utils import QtiFeatureLogger, QtiFeatureUtils
from build_types import BuildConfig, BuildPaths, BuildStatus, FeatureLayers

logger = QtiFeatureLogger()


def parser_config() -> ArgumentParser:
    parser = ArgumentParser()
    parser.add_argument("--input_path", type=str, default=constants.INPUT_PATH)
    parser.add_argument("--out_dir", type=str, required=True)
    parser.add_argument("--schema", type=str, default=None)
    parser.add_argument("--profile", type=str, default=constants.DEFAULT_PROFILE)
    parser.add_argument("--target", type=str, required=True)
    parser.add_argument("--target_suffix", type=str, default="",
                        help="TARGET_BOARD_SUFFIX; selects the QC per-target_suffix "
                             "overlay. Legitimately empty for targets without a suffix.")
    parser.add_argument("--product", type=str, default="",
                        help="TARGET_PRODUCT; selects the OEM per-product overlay.")
    parser.add_argument("--params", default={})
    return parser


def get_dependency_validation_level(target: str) -> str:
    """
    Determine effective dependency validation level.

    Priority: Environment variable > DEPENDENCY_VALIDATION_WARNING_TARGETS > default

    INPUT:
        target: build target name
    OUTPUT:
        CFC_DEPENDENCY_VALIDATION_LEVEL when set to a known level,
        DEPENDENCY_VALIDATION_WARNING when target matches DEPENDENCY_VALIDATION_WARNING_TARGETS,
        DEPENDENCY_VALIDATION_ENFORCING otherwise.
    """
    # Priority 1: Environment variable
    # Switch the dependency validation level for a local build without editing the tool,
    # e.g. "export CFC_DEPENDENCY_VALIDATION_LEVEL=warning". An unknown value is ignored.
    env_name = "CFC_DEPENDENCY_VALIDATION_LEVEL"
    level = os.environ.get(env_name, "").strip()
    if level:
        if level in (constants.DEPENDENCY_VALIDATION_ENFORCING, constants.DEPENDENCY_VALIDATION_WARNING):
            logger.info(f"[main]: dependency validation level set to '{level}' (env {env_name}={level})")
            return level
        logger.warning(f"[main]: invalid env {env_name}='{level}' (expected "
                       f"'{constants.DEPENDENCY_VALIDATION_ENFORCING}' or '{constants.DEPENDENCY_VALIDATION_WARNING}')")

    # Priority 2: Check if target is in DEPENDENCY_VALIDATION_WARNING_TARGETS list
    if target in constants.DEPENDENCY_VALIDATION_WARNING_TARGETS:
        logger.info(f"[main]: dependency validation level set to '{constants.DEPENDENCY_VALIDATION_WARNING}' "
                   f"(target '{target}' in DEPENDENCY_VALIDATION_WARNING_TARGETS)")
        return constants.DEPENDENCY_VALIDATION_WARNING

    # Priority 3: Default
    logger.info(f"[main]: dependency validation level set to '{constants.DEFAULT_DEPENDENCY_VALIDATION_LEVEL}' (default)")
    return constants.DEFAULT_DEPENDENCY_VALIDATION_LEVEL


def resolve_feature_layers(config: BuildConfig) -> tuple[int, list]:
    """Three-step layered discovery.

    INPUT:
        config: BuildConfig with input_path, profile, target, target_suffix, product
    OUTPUT:
        (0, layers) always; never fails the build.

    Step 1  <module>/<profile>/<target>/features-value.yaml
    Step 2  <...>/overlays/suffix/<target><target_suffix>-features.yaml    (optional)
    Step 3  <...>/overlays/product/<product>-features.yaml                 (optional)

    A <profile>/<target> directory with no features-value.yaml is skipped with
    a warning, along with its overlays. A module with no <target>/ directory
    contributes nothing.

    Resolving zero platform directories (missing input path, no matching
    <profile>/<target> directory, or none with a baseline file) is not an
    error for either variant: it yields an empty layer list and the build
    proceeds with header-only artifacts, same as the pre-overlay tool.
    """
    layers = []
    if not os.path.exists(config.input_path):
        logger.warning(f"[main]: input yaml fragment path {config.input_path} does not exist")
        return 0, layers

    root = Path(config.input_path)
    # sorted() pins the stitch order: rglob follows directory order, which varies
    # between machines, and the stitched content is hashed for incremental build.
    platform_dirs = sorted(
        p for p in root.rglob(f"*/{config.profile}/{config.target}") if p.is_dir())

    for platform_dir in platform_dirs:
        baseline = platform_dir / constants.BASELINE_YAML_NAME
        if not baseline.is_file():
            # Not fatal (matches the pre-overlay tool, where an empty
            # <target>/ directory simply contributed nothing). The overlays
            # under this directory are skipped too: they can only modify
            # features their own baseline defines.
            logger.warning(
                f"[main]: '{platform_dir}' exists but has no "
                f"{constants.BASELINE_YAML_NAME}; skipping this directory")
            continue

        suffix_overlay = None
        if config.target_suffix:
            # Concatenate verbatim: the suffix carries its own separator where one
            # is needed (kalama + 64, bengal + _515), so never insert one here.
            overlay_name = (f"{config.target}{config.target_suffix}"
                            f"{constants.OVERLAY_YAML_SUFFIX}")
            candidate = (platform_dir / constants.OVERLAY_DIR /
                         constants.OVERLAY_SUFFIX_DIR / overlay_name)
            if candidate.is_file():
                suffix_overlay = str(candidate)

        product_overlay = None
        if config.product:
            overlay_name = f"{config.product}{constants.OVERLAY_YAML_SUFFIX}"
            candidate = (platform_dir / constants.OVERLAY_DIR /
                         constants.OVERLAY_PRODUCT_DIR / overlay_name)
            if candidate.is_file():
                product_overlay = str(candidate)

        layers.append(FeatureLayers(platform_dir=str(platform_dir),
                                    baseline=str(baseline),
                                    suffix_overlay=suffix_overlay,
                                    product_overlay=product_overlay))

    return 0, layers


def run(config: BuildConfig, paths: BuildPaths, layers: list) -> int:
    """
    INPUT:
        config: build identity and input configuration
        paths:  all output/intermediate file paths
        layers: feature layers resolved by resolve_feature_layers()
    OUTPUT:
        0:  pipeline completed successfully.
        -1: pipeline failed.
    """
    logger.info("[main]: Stitching and parsing yaml files")
    ret, stitch = parse_and_stitch(layers, config, paths.yaml_out_dir)
    if ret != 0:
        logger.error(f"[main]: stitch & parse failed for target: {config.target} and profile: {config.profile}")
        return -1
    logger.info("[main]: Stitching and parsing successful")

    validator = QtiFeatureValidator()
    # Schema-validate every layer BEFORE merging. merge_overlays() drops the
    # overlay sections, so validating only the merged view would let a malformed
    # overlay file through unchecked.
    ret = validator.validate_schema(stitch.feature_dict, stitch.schema_dict)
    if ret != 0:
        logger.error(f"[main]: schema validation failed for target: {config.target} and profile: {config.profile}")
        return -1
    logger.info("[main]: schema validation successful")

    ret, merged_dict = merge_overlays(stitch.feature_dict, stitch.layers)
    if ret != 0:
        logger.error(f"[main]: overlay merge failed for target: {config.target} and profile: {config.profile}")
        return -1
    logger.info("[main]: overlay merge successful")

    # depends_on has to be evaluated against the effective post-override values.
    ret = validator.validate_dependency(QtiFeatureUtils.get_all_feature_nodes(merged_dict),
                                        config.dependency_validation_level)
    if ret != 0:
        logger.error(f"[main]: dependency validation failed for target: {config.target} and profile: {config.profile}")
        return -1

    generator = QtiFeatureGenerator()
    ret = generator.generate(merged_dict, paths.gen_out_dir, build_variant=config.build_variant)
    if ret != 0:
        logger.error(f"[main]: generator failed for target: {config.target} and profile: {config.profile}")
        return -1
    logger.info("[main]: generator successful")

    # Deliberately pre-merge: stitch.combined_content still has baseline and
    # overlay as separate sections (dump_hash below must hash this same,
    # unmerged text -- see incremental_build.py). The generated artifacts
    # above already reflect merged_dict (post-override); this central yaml is
    # a raw-input record, not a "what actually shipped" view. Reading a
    # feature's effective value means checking config.mk/qc_native_features.h
    # /FeatureQuery.java, not this file.
    ret = dump_centralized_file(stitch.combined_content, paths.central_yaml)
    if ret != 0:
        logger.error(f"[main]: saving autogenerated central yaml failed for target: {config.target} and profile: {config.profile}")
        return -1

    ret = dump_hash(stitch.combined_content, paths.snapshot_yaml)
    if ret != 0:
        logger.error(f"[main]: saving central file metadata failed for target: {config.target} and profile: {config.profile}")
        return -1

    ret = save_artifact_snapshot(paths)
    if ret != 0:
        logger.error(f"[main]: saving artifact metadata failed for target: {config.target} and profile: {config.profile}")
        return -1

    logger.info("[main] build complete")
    return 0


def main() -> int:
    parser = parser_config()
    args = parser.parse_args()

    build_variant = constants.get_variant(args.target)
    dependency_validation_level = get_dependency_validation_level(args.target)
    schema = args.schema or constants.SCHEMA_FILE_PATH

    config = BuildConfig(
        input_path=args.input_path,
        out_dir=args.out_dir,
        schema_config_path=schema,
        profile=args.profile,
        target=args.target,
        target_suffix=args.target_suffix,
        product=args.product,
        build_variant=build_variant,
        dependency_validation_level=dependency_validation_level,
        extra_params=args.params,
    )
    paths = BuildPaths(out_dir=args.out_dir, build_variant=build_variant)

    logger.info("[main]: Starting...")
    logger.info(f"[main]: target={config.target} target_suffix='{config.target_suffix}' "
                f"product='{config.product}' profile={config.profile} "
                f"dependency_validation_level={config.dependency_validation_level}")
    logger.info("[main]: Resolving feature layers")
    ret, layers = resolve_feature_layers(config)
    if ret != 0:
        logger.error("[main] feature layer resolution failed")
        logger.error("[main] build aborted")
        return -1
    if not layers:
        # Deliberately not fatal (matches the pre-overlay tool): with zero
        # layers the build continues and writes header-only artifacts.
        logger.warning(f"[main]: No feature layers resolved for target: {config.target} and profile: {config.profile}")
    else:
        logger.info(f"[main]: Resolved {len(layers)} platform director(ies)")
        # The proposal says a missing overlay is skipped silently, so log what was
        # actually picked up at info level -- otherwise a misspelled overlay
        # filename produces no diagnosable output at all.
        for layer in layers:
            for overlay in layer.overlay_files():
                logger.info(f"[main]: overlay resolved: {overlay}")

    ret, status = incremental_build(layers, config, paths)
    if ret != 0:
        logger.error("[main] error in incremental build.")
        logger.error("[main] build aborted")
        return -1
    if status == BuildStatus.FULL_RUN:
        return run(config, paths, layers)
    if status == BuildStatus.NO_CHANGE:
        logger.info("[main] No change detected. Skipping build.")
        return 0
    logger.error("[main] unknown error.")
    return -1


if __name__ == '__main__':
    sys.exit(main())
