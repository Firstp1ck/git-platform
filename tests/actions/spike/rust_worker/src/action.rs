//! Action metadata (`action.yml` / `action.yaml`) parsing and safe tarball extraction.

#![forbid(unsafe_code)]

use flate2::read::GzDecoder;
use serde_norway::Value as YamlValue;
use std::collections::BTreeMap;
use std::fs;
use std::io::{self, Cursor};
use std::path::{Component, Path, PathBuf};
use tar::{Archive, EntryType};

const MAX_ARCHIVE_FILES: usize = 4096;
const MAX_ARCHIVE_BYTES: u64 = 128 * 1024 * 1024;

#[derive(Debug, Clone)]
pub struct ActionInputDef {
    pub default: Option<String>,
    #[allow(dead_code)]
    pub required: bool,
}

#[derive(Debug, Clone)]
pub struct ActionOutputDef {
    pub value: Option<String>,
}

#[derive(Debug, Clone)]
pub struct CompositeStep {
    pub id: Option<String>,
    pub if_expr: Option<String>,
    pub run: Option<String>,
    pub shell: Option<String>,
    pub working_directory: Option<String>,
    pub uses: Option<String>,
    pub env: BTreeMap<String, String>,
    pub with: BTreeMap<String, String>,
    pub continue_on_error: Option<String>,
}

#[derive(Debug, Clone)]
pub enum ActionRuns {
    Node {
        pre: Option<String>,
        pre_if: Option<String>,
        main: String,
        post: Option<String>,
        post_if: Option<String>,
    },
    Composite {
        steps: Vec<CompositeStep>,
    },
}

#[derive(Debug, Clone)]
pub struct ActionMetadata {
    pub inputs: BTreeMap<String, ActionInputDef>,
    pub outputs: BTreeMap<String, ActionOutputDef>,
    pub runs: ActionRuns,
}

pub fn load_action_metadata(action_dir: &Path) -> io::Result<ActionMetadata> {
    let yml = action_dir.join("action.yml");
    let yaml = action_dir.join("action.yaml");
    let path = if yml.is_file() {
        yml
    } else if yaml.is_file() {
        yaml
    } else {
        return Err(io::Error::new(
            io::ErrorKind::NotFound,
            format!("no action.yml or action.yaml in {}", action_dir.display()),
        ));
    };
    let text = fs::read_to_string(&path)?;
    parse_action_yaml(&text)
}

fn yaml_scalar_to_string(v: &YamlValue) -> Option<String> {
    match v {
        YamlValue::Null => None,
        YamlValue::Bool(b) => Some(if *b { "true" } else { "false" }.to_string()),
        YamlValue::Number(n) => Some(n.to_string()),
        YamlValue::String(s) => Some(s.clone()),
        _ => None,
    }
}

fn mapping_get<'a>(map: &'a serde_norway::Mapping, key: &str) -> Option<&'a YamlValue> {
    for (k, v) in map {
        if let Some(s) = k.as_str() {
            if s.eq_ignore_ascii_case(key) {
                return Some(v);
            }
        }
    }
    None
}

pub fn parse_action_yaml(text: &str) -> io::Result<ActionMetadata> {
    let root: YamlValue = serde_norway::from_str(text).map_err(|e| {
        io::Error::new(io::ErrorKind::InvalidData, format!("invalid action YAML: {e}"))
    })?;
    let map = root
        .as_mapping()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "action YAML root not mapping"))?;

    let mut inputs = BTreeMap::new();
    if let Some(inp_map) = mapping_get(map, "inputs").and_then(YamlValue::as_mapping) {
        for (k, v) in inp_map {
            let Some(key) = k.as_str() else { continue };
            let (default, required) = if let Some(m) = v.as_mapping() {
                let def = mapping_get(m, "default").and_then(yaml_scalar_to_string);
                let req = mapping_get(m, "required")
                    .and_then(YamlValue::as_bool)
                    .unwrap_or(false);
                (def, req)
            } else {
                (None, false)
            };
            inputs.insert(
                key.to_string(),
                ActionInputDef { default, required },
            );
        }
    }

    let mut outputs = BTreeMap::new();
    if let Some(out_map) = mapping_get(map, "outputs").and_then(YamlValue::as_mapping) {
        for (k, v) in out_map {
            let Some(key) = k.as_str() else { continue };
            let value = v
                .as_mapping()
                .and_then(|m| mapping_get(m, "value"))
                .and_then(yaml_scalar_to_string);
            outputs.insert(key.to_string(), ActionOutputDef { value });
        }
    }

    let runs_map = mapping_get(map, "runs")
        .and_then(YamlValue::as_mapping)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "action missing runs mapping"))?;
    let using = mapping_get(runs_map, "using")
        .and_then(yaml_scalar_to_string)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "action missing runs.using"))?;

    let runs = match using.to_ascii_lowercase().as_str() {
        "node16" | "node20" | "node24" => {
            let main = mapping_get(runs_map, "main")
                .and_then(yaml_scalar_to_string)
                .ok_or_else(|| {
                    io::Error::new(io::ErrorKind::InvalidData, "node action missing runs.main")
                })?;
            ActionRuns::Node {
                pre: mapping_get(runs_map, "pre").and_then(yaml_scalar_to_string),
                pre_if: mapping_get(runs_map, "pre-if").and_then(yaml_scalar_to_string),
                main,
                post: mapping_get(runs_map, "post").and_then(yaml_scalar_to_string),
                post_if: mapping_get(runs_map, "post-if").and_then(yaml_scalar_to_string),
            }
        }
        "composite" => {
            let raw_steps = mapping_get(runs_map, "steps")
                .and_then(YamlValue::as_sequence)
                .ok_or_else(|| {
                    io::Error::new(
                        io::ErrorKind::InvalidData,
                        "composite action missing runs.steps",
                    )
                })?;
            let mut steps = Vec::with_capacity(raw_steps.len());
            for item in raw_steps {
                let sm = item.as_mapping().ok_or_else(|| {
                    io::Error::new(io::ErrorKind::InvalidData, "composite step not a mapping")
                })?;
                let mut env = BTreeMap::new();
                if let Some(em) = mapping_get(sm, "env").and_then(YamlValue::as_mapping) {
                    for (ek, ev) in em {
                        if let (Some(k), Some(v)) = (ek.as_str(), yaml_scalar_to_string(ev)) {
                            env.insert(k.to_string(), v);
                        }
                    }
                }
                let mut with = BTreeMap::new();
                if let Some(wm) = mapping_get(sm, "with").and_then(YamlValue::as_mapping) {
                    for (wk, wv) in wm {
                        if let (Some(k), Some(v)) = (wk.as_str(), yaml_scalar_to_string(wv)) {
                            with.insert(k.to_string(), v);
                        }
                    }
                }
                steps.push(CompositeStep {
                    id: mapping_get(sm, "id").and_then(yaml_scalar_to_string),
                    if_expr: mapping_get(sm, "if").and_then(yaml_scalar_to_string),
                    run: mapping_get(sm, "run").and_then(yaml_scalar_to_string),
                    shell: mapping_get(sm, "shell").and_then(yaml_scalar_to_string),
                    working_directory: mapping_get(sm, "working-directory")
                        .and_then(yaml_scalar_to_string),
                    uses: mapping_get(sm, "uses").and_then(yaml_scalar_to_string),
                    env,
                    with,
                    continue_on_error: mapping_get(sm, "continue-on-error")
                        .and_then(yaml_scalar_to_string),
                });
            }
            ActionRuns::Composite { steps }
        }
        other => {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                format!("unsupported action runs.using: {other}"),
            ));
        }
    };

    Ok(ActionMetadata {
        inputs,
        outputs,
        runs,
    })
}

/// Safely unpack a GitHub-style action `.tar.gz` into `dest_dir`, stripping the single top-level
/// archive directory prefix (e.g. `actions-checkout-11d5960/`).
///
/// Rejects symlinks, hardlinks, absolute paths, `..` traversal, and archives exceeding bounds.
pub fn extract_tar_gz(archive_bytes: &[u8], dest_dir: &Path) -> io::Result<()> {
    if dest_dir.exists() {
        fs::remove_dir_all(dest_dir)?;
    }
    fs::create_dir_all(dest_dir)?;

    let decoder = GzDecoder::new(Cursor::new(archive_bytes));
    let mut archive = Archive::new(decoder);

    let mut files_count = 0usize;
    let mut total_bytes = 0u64;

    for entry_res in archive.entries()? {
        let mut entry = entry_res?;
        let kind = entry.header().entry_type();
        if matches!(
            kind,
            EntryType::XGlobalHeader | EntryType::XHeader | EntryType::GNULongName | EntryType::GNULongLink
        ) {
            continue;
        }
        if kind != EntryType::Regular && kind != EntryType::Directory {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("refusing non-regular tar entry type: {kind:?}"),
            ));
        }

        let rel_path = entry.path()?.into_owned();
        let stripped = strip_first_component(&rel_path)?;
        let Some(target_rel) = stripped else {
            continue;
        };

        let target = dest_dir.join(&target_rel);
        if kind == EntryType::Directory {
            fs::create_dir_all(&target)?;
            continue;
        }

        files_count += 1;
        if files_count > MAX_ARCHIVE_FILES {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "action archive exceeds file count limit",
            ));
        }
        let size = entry.header().size()?;
        total_bytes = total_bytes.saturating_add(size);
        if total_bytes > MAX_ARCHIVE_BYTES {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "action archive exceeds byte size limit",
            ));
        }

        if let Some(parent) = target.parent() {
            fs::create_dir_all(parent)?;
        }
        let mut out = fs::File::create(&target)?;
        io::copy(&mut entry, &mut out)?;
    }
    Ok(())
}

fn strip_first_component(path: &Path) -> io::Result<Option<PathBuf>> {
    let mut comps = Vec::new();
    for c in path.components() {
        match c {
            Component::Normal(seg) => comps.push(seg),
            Component::CurDir => {}
            Component::ParentDir | Component::RootDir | Component::Prefix(_) => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("unsafe path in tar archive: {}", path.display()),
                ));
            }
        }
    }
    if comps.len() <= 1 {
        return Ok(None);
    }
    let mut out = PathBuf::new();
    for seg in &comps[1..] {
        out.push(seg);
    }
    Ok(Some(out))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_composite_action() {
        let yaml = r#"
name: digest-file
inputs:
  path:
    required: true
outputs:
  sha256:
    value: ${{ steps.hash.outputs.sha256 }}
runs:
  using: composite
  steps:
    - id: hash
      shell: bash
      env:
        INPUT_FILE: ${{ inputs.path }}
      run: echo hi
"#;
        let meta = parse_action_yaml(yaml).unwrap();
        assert!(meta.inputs.contains_key("path"));
        assert_eq!(
            meta.outputs.get("sha256").unwrap().value.as_deref(),
            Some("${{ steps.hash.outputs.sha256 }}")
        );
        match meta.runs {
            ActionRuns::Composite { steps } => {
                assert_eq!(steps.len(), 1);
                assert_eq!(steps[0].id.as_deref(), Some("hash"));
                assert_eq!(steps[0].shell.as_deref(), Some("bash"));
            }
            _ => panic!("expected composite"),
        }
    }

    #[test]
    fn parses_node_action_with_defaults() {
        let yaml = r#"
name: Cache
inputs:
  fail-on-cache-miss:
    default: 'false'
  clean:
    default: true
  filter:
    default: null
runs:
  using: node20
  main: dist/restore/index.js
  post: dist/save/index.js
  post-if: "success()"
"#;
        let meta = parse_action_yaml(yaml).unwrap();
        assert_eq!(meta.inputs["fail-on-cache-miss"].default.as_deref(), Some("false"));
        assert_eq!(meta.inputs["clean"].default.as_deref(), Some("true"));
        assert_eq!(meta.inputs["filter"].default, None);
        match meta.runs {
            ActionRuns::Node { main, post, post_if, .. } => {
                assert_eq!(main, "dist/restore/index.js");
                assert_eq!(post.as_deref(), Some("dist/save/index.js"));
                assert_eq!(post_if.as_deref(), Some("success()"));
            }
            _ => panic!("expected node"),
        }
    }
}
