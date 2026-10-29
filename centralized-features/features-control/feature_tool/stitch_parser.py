# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

#!/usr/bin/python
import sys
import os
from pathlib import Path
root_dir = str(Path.cwd())
pyyaml_path = os.path.join(root_dir, "external", "python", "pyyaml", "lib")
sys.path.insert(0, pyyaml_path)
import yaml
from typing import List
import central_feature_tool_constants as constants
from common_utils import QtiFeatureLogger, QtiFeatureUtils, QtiFeatureConstants
from build_types import BuildConfig, FeatureLayers, StitchResult

logger = QtiFeatureLogger()

# Captured once at import time rather than inside section_key()/
# get_provenance_data(): section_key() must produce the *same* key at
# insert time (get_combined_content) and lookup time (merge_overlays), so
# resolving Path.cwd() fresh on every call would make that consistency
# depend on nothing having changed the process's working directory in
# between -- fragile for something this load-bearing, even though nothing
# in the current pipeline calls os.chdir() mid-run.
_WORKSPACE_ROOT = str(Path.cwd()) + '/'


def section_key(file_path: str) -> str:
    """Return the top-level central-yaml key for a fragment file.

    The key is the workspace-relative path with '/' replaced by '__', so every
    fragment lands in its own section and the source file stays identifiable.
    """
    root = str(Path(file_path).resolve())
    root = root.replace(_WORKSPACE_ROOT, "", 1)
    return root.replace("/", "__")


def ordered_layer_files(layers: List[FeatureLayers]) -> List[str]:
    """Flatten resolved layers into one list in override priority order."""
    files = []
    for layer in layers:
        files.extend(layer.ordered_files())
    return files


def get_provenance_data(file_path: str) -> str:
    root = str(Path(file_path).resolve())
    root = root.replace(_WORKSPACE_ROOT, "", 1)
    provenance_data = (
        f"provenance_data:\n"
        f"  source_file: {root}\n"
        f"  module_git_path: ''\n"
        f"  manifest_linkfile_path: {file_path}\n")
    return provenance_data


def get_metadata(profile: str, target: str, version: str = '""',
                 target_suffix: str = "", product: str = "") -> str:
    # target_suffix and product are always emitted quoted: a bare suffix like
    # 64 or 612 would otherwise be parsed back as an integer and fail the
    # 'string' type check in central_metadata_schema.
    metadata = (
        f"metadata:\n"
        f"  version: {version}\n"
        f"  generated_by: {constants.CREATED_BY}\n"
        f"  profile: {profile}\n"
        f"  target: {target}\n"
        f'  target_suffix: "{target_suffix}"\n'
        f'  product: "{product}"\n'
    )
    return metadata


def load_schema(schema_config_path: str) -> dict:
    try:
        with open(schema_config_path, 'r', encoding='utf-8') as schema_yaml:
            schema_dict = yaml.safe_load(schema_yaml)
            if schema_dict is None:
                logger.error("[parse_and_stitch]: error parsing schema yaml")
                return {}
        logger.info(f"[parse_and_stitch]: parsed schema yaml: {schema_config_path}")
        return schema_dict
    except FileNotFoundError as e:
        logger.error(f"[parse_and_stitch]: File not found {e}")
        return {}
    except Exception as e:
        logger.error(f"[parse_and_stitch]: {e}")
        return {}


def dump_centralized_file(combined_features: str, centralized_file_path: str) -> int:
    try:
        with open(centralized_file_path, 'w', encoding='utf-8') as centralized_features_file:
            centralized_features_file.write(constants.CENTRAL_YAML_HEADER)
            centralized_features_file.write(combined_features)
        return 0
    except FileNotFoundError as e:
        logger.error(f"[parse_and_stitch]: File not found {e}")
        return -1
    except Exception as e:
        logger.error(f"[parse_and_stitch]: {e}")
        return -1


def indent_content(content: str, indent_level: int = 2) -> str:
    indent = " " * indent_level
    return "\n".join(f"{indent}{line}" for line in content.splitlines())


def get_combined_content(yaml_file_list: List[str]) -> str:
    """ read all fragment yaml files and return the combined text.

    The list is expected in override priority order (baseline, then suffix
    overlay, then product overlay) so the central yaml reads bottom-up.
    """
    combined_content = ""
    try:
        for path in yaml_file_list:
            key = section_key(path)
            with open(path, 'r') as fragment_yaml:
                logger.info(f"[parse_and_stitch]: parsing fragment yaml: {path}")
                raw_data = fragment_yaml.read().strip()
                combined_content += key + ':\n'
                combined_content += indent_content(get_provenance_data(path), 2) + "\n"
                combined_content += indent_content(raw_data, 2) + "\n"
        return combined_content
    except Exception as e:
        logger.error(f"[parse_and_stitch]: Error parsing and stitching fragments: {e}")
        return None


def merge_overlays(feature_dict: dict, layers: List[FeatureLayers]) -> tuple[int, dict | None]:
    """Apply each module's overlay layers onto its own baseline section.

    INPUT:
        feature_dict: parsed central dict, one section per resolved fragment
        layers:       resolved layers, used to tell baseline from overlay
    OUTPUT:
        (0, merged_dict) on success
        (-1, None)       when an overlay introduces an unknown feature,
                          redefines an existing feature's datatype/scope, or a
                          feature name is duplicated -- either within one
                          baseline's module groups, or across two different
                          modules' baselines (feature names must be globally
                          unique for this build; the module prefix in
                          feature_<module>_<name> exists precisely to keep
                          them that way, but nothing enforced it before this)

    Overlay files repeat the whole feature block, so a matching
    overlay feature replaces the baseline node wholesale rather than being
    merged field by field.

    An overlay may only modify features its own baseline already defines, and
    may only change feature_value -- redefining feature_datatype or
    feature_scope is rejected. Schema requires every feature block to carry
    both fields, so a wholesale-replace overlay would otherwise be able to
    silently flip a feature's type or visibility relative to what native/Java
    consumers were compiled against.

    Runs in two passes -- validate every overlay against its own baseline
    first, without mutating anything or dropping any section, then only
    apply overrides once the whole set has validated clean. Applies directly
    to feature_dict (no defensive copy): callers do not use their feature_dict
    after this call, so there's nothing to protect it from.

    Overlay sections are dropped from the returned dict. This is required, not
    cosmetic: the generators iterate every feature node without deduplication,
    so leaving both sections in place would emit the same feature twice (a
    duplicate 'public static final' field is a Java compile error).
    """
    # Always hand back a dict: callers feed the result straight into
    # get_all_feature_nodes(), which would raise on None.
    if not feature_dict:
        return 0, {}

    merged = feature_dict
    ret = 0
    # (base_features, feature_name, feature_node, overlay_path) queued for
    # pass 2, in the same low->high priority order they were discovered in.
    plan = []
    # name -> baseline path that first defined it, accumulated across every
    # layer in this call so a name reused by two different modules' baselines
    # is caught, not just a name reused twice within one baseline.
    seen_names = {}

    for layer in layers:
        base_section = merged.get(section_key(layer.baseline))
        if base_section is None:
            continue
        # get_all_feature_nodes() flattens by feature name alone; if the same
        # name appears under two different module groups in this baseline, it
        # silently collapses to whichever one iter_feature_nodes() visits
        # last, and an override below would then target an arbitrary one of
        # them. Detect that before it can happen, not after. Materialized
        # once and reused for both checks below -- iter_feature_nodes() walks
        # the whole tree, and get_all_feature_nodes() would otherwise re-walk
        # it a second time just to build the same pairs into a dict.
        base_pairs = list(QtiFeatureUtils.iter_feature_nodes(base_section))
        base_names = [name for name, _ in base_pairs]
        base_features = dict(base_pairs)
        if len(base_names) != len(base_features):
            dupes = sorted({n for n in base_names if base_names.count(n) > 1})
            logger.error(
                f"[merge_overlays]: baseline '{layer.baseline}' defines duplicate "
                f"feature name(s) {dupes} across different module groups; an "
                f"overlay override would target an arbitrary one of them.")
            ret = -1
            continue

        for name in base_features:
            if name in seen_names and seen_names[name] != layer.baseline:
                logger.error(
                    f"[merge_overlays]: feature '{name}' is defined in both "
                    f"'{seen_names[name]}' and '{layer.baseline}'; feature "
                    f"names must be globally unique across all modules.")
                ret = -1
                continue
            seen_names[name] = layer.baseline
        # Values are references into 'merged', so updating a node here mutates
        # the tree in place and later overlays see the already-overridden node.

        for overlay_path in layer.overlay_files():
            overlay_section = merged.get(section_key(overlay_path))
            if overlay_section is None:
                continue
            for feature_name, feature_node in QtiFeatureUtils.iter_feature_nodes(overlay_section):
                if feature_name not in base_features:
                    logger.error(
                        f"[merge_overlays]: overlay '{overlay_path}' defines feature "
                        f"'{feature_name}' which is not present in baseline "
                        f"'{layer.baseline}'. Overlays may only modify features the "
                        f"baseline already defines.")
                    ret = -1
                    continue
                base_node = base_features[feature_name]
                base_dtype = base_node.get(QtiFeatureConstants.FEATURE_TYPE_KEY)
                overlay_dtype = feature_node.get(QtiFeatureConstants.FEATURE_TYPE_KEY)
                if overlay_dtype != base_dtype:
                    logger.error(
                        f"[merge_overlays]: overlay '{overlay_path}' redefines feature "
                        f"'{feature_name}' feature_datatype from '{base_dtype}' to "
                        f"'{overlay_dtype}'. Overlays may only override feature_value, "
                        f"not the feature's type.")
                    ret = -1
                    continue
                base_scope = base_node.get(QtiFeatureConstants.FEATURE_SCOPE_KEY)
                overlay_scope = feature_node.get(QtiFeatureConstants.FEATURE_SCOPE_KEY)
                if overlay_scope != base_scope:
                    logger.error(
                        f"[merge_overlays]: overlay '{overlay_path}' redefines feature "
                        f"'{feature_name}' feature_scope from {base_scope} to "
                        f"{overlay_scope}. Overlays may only override feature_value, "
                        f"not the feature's scope.")
                    ret = -1
                    continue
                plan.append((base_features, feature_name, feature_node, overlay_path))

    if ret != 0:
        return ret, None

    for base_features, feature_name, feature_node, overlay_path in plan:
        logger.info(
            f"[merge_overlays]: '{feature_name}' overridden by {overlay_path}")
        base_features[feature_name].clear()
        base_features[feature_name].update(feature_node)

    for layer in layers:
        for overlay_path in layer.overlay_files():
            merged.pop(section_key(overlay_path), None)

    return 0, merged


def parse_and_stitch(layers: List[FeatureLayers], config: BuildConfig, yaml_out_dir: str) -> tuple[int, StitchResult | None]:
    """
    INPUT:
        layers: resolved feature layers (baseline + optional overlays) per module
        config: BuildConfig with profile, target, target_suffix, product, schema_config_path
    OUTPUT:
        (0, StitchResult)  on success
        (-1, None)         on failure
    """
    try:
        if not os.path.exists(yaml_out_dir):
            os.makedirs(yaml_out_dir, exist_ok=True)
            logger.info(f"[parse_and_stitch]: created directory: '{yaml_out_dir}'")

        schema_dict = {}
        if not os.path.exists(config.schema_config_path):
            logger.warning("[parse_and_stitch]: schema file does not exist")
        else:
            schema_dict = load_schema(config.schema_config_path)
            if not schema_dict:
                logger.warning("[parse_and_stitch]: schema.yaml is empty")


        metadata = get_metadata(config.profile, config.target, schema_dict.get('version', '""'),
                               config.target_suffix, config.product)

        feature_yaml_data = get_combined_content(ordered_layer_files(layers))
        if feature_yaml_data is None:
            return -1, None
        combined_content = metadata + feature_yaml_data
        feature_dict = yaml.safe_load(combined_content)
        return 0, StitchResult(feature_dict=feature_dict, schema_dict=schema_dict,
                               combined_content=combined_content, layers=layers)
    except FileNotFoundError as e:
        logger.error(f"[parse_and_stitch]: File not found {e}")
        return -1, None
    except OSError as e:
        logger.error(f"[parse_and_stitch]: Failed to create output directory: {e}")
        return -1, None
    except Exception as e:
        logger.error(f"[parse_and_stitch]: {e}")
        return -1, None
