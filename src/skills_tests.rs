//! SKILL 管理器的纯逻辑测试：frontmatter（含 metadata/tags）、规范校验、扫描、卡片刻画、
//! slug、存储往返，以及一次真实 git 克隆。
//! （由 `skills.rs` 以 `#[path]` 引入）

use super::*;

fn test_tmp_dir(name: &str) -> PathBuf {
    let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("target")
        .join("test-tmp")
        .join(name);
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).unwrap();
    dir
}

fn write(path: &Path, content: &str) {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).unwrap();
    }
    fs::write(path, content).unwrap();
}

fn source(id: &str, kind: &str, url: &str) -> SkillSource {
    SkillSource {
        id: id.to_string(),
        name: id.to_string(),
        url: url.to_string(),
        branch: String::new(),
        subdir: String::new(),
        added_at: String::new(),
        kind: kind.to_string(),
    }
}

#[test]
fn parses_a_basic_frontmatter() {
    let (front, body) = parse_frontmatter(
        "---\nname: code-review\ndescription: 审查改动并给出风险清单。\nversion: 1.2.0\nlicense: MIT\n---\n\n# 用法\n",
    );
    assert_eq!(front.get("name").map(String::as_str), Some("code-review"));
    assert_eq!(front.get("version").map(String::as_str), Some("1.2.0"));
    assert_eq!(front.get("license").map(String::as_str), Some("MIT"));
    assert!(body.contains("# 用法"));
}

#[test]
fn handles_quotes_comments_and_block_scalars() {
    let (front, _) = parse_frontmatter(
        "---\nname: \"quoted-name\"  # 行内注释\ndescription: >\n  第一行\n  第二行\nsummary: |\n  保留换行\n  第二行\n---\nbody\n",
    );
    assert_eq!(front.get("name").map(String::as_str), Some("quoted-name"));
    assert_eq!(
        front.get("description").map(String::as_str),
        Some("第一行 第二行")
    );
    assert_eq!(
        front.get("summary").map(String::as_str),
        Some("保留换行\n第二行")
    );
}

#[test]
fn reads_metadata_nested_mapping_and_lists() {
    let (front, _) = parse_frontmatter(
        "---\nname: pdf-tools\ndescription: 处理 PDF。\nmetadata:\n  author: acme\n  version: \"2.1.0\"\nallowed-tools: Read, Write\nkeywords:\n  - pdf\n  - ocr\n---\n",
    );
    assert_eq!(
        front.get("metadata.author").map(String::as_str),
        Some("acme")
    );
    assert_eq!(
        front.get("metadata.version").map(String::as_str),
        Some("2.1.0")
    );
    assert_eq!(
        front.get("allowed-tools").map(String::as_str),
        Some("Read, Write")
    );
    assert_eq!(front.get("keywords").map(String::as_str), Some("pdf, ocr"));
    assert_eq!(
        split_list("pdf, ocr"),
        vec!["pdf".to_string(), "ocr".to_string()]
    );
}

#[test]
fn missing_frontmatter_keeps_the_body() {
    let (front, body) = parse_frontmatter("# 标题\n\n说明文字。\n");
    assert!(front.is_empty());
    assert!(body.contains("说明文字"));
}

#[test]
fn summary_collapses_whitespace_and_truncates() {
    let text = "  很多   空格 和换行\n\n都要压平 ";
    assert_eq!(summarize(text), "很多 空格 和换行 都要压平");
    let long: String = "字".repeat(DESCRIPTION_LIMIT + 20);
    let summarized = summarize(&long);
    assert!(summarized.chars().count() <= DESCRIPTION_LIMIT + 1);
    assert!(summarized.ends_with('…'));
}

#[test]
fn spec_validation_flags_missing_and_invalid_fields() {
    let mut front = BTreeMap::new();
    assert_eq!(spec_problems(&front).len(), 2);

    front.insert("name".to_string(), "Code Review".to_string());
    front.insert("description".to_string(), "审查。".to_string());
    assert!(spec_problems(&front).iter().any(|p| p.contains("name")));
    assert!(is_valid_skill_name("code-review"));
    assert!(is_valid_skill_name("pdf"));
    assert!(!is_valid_skill_name("Code-Review"));
    assert!(!is_valid_skill_name("-pdf"));
    assert!(!is_valid_skill_name("pdf--tools"));
    assert!(!is_valid_skill_name("a".repeat(65).as_str()));

    front.insert("name".to_string(), "code-review".to_string());
    assert!(spec_problems(&front).is_empty());
}

#[test]
fn finds_nested_skill_files_and_skips_noise() {
    let root = test_tmp_dir("skills-scan");
    write(&root.join("SKILL.md"), "---\nname: root-skill\n---\n");
    write(
        &root.join("nested/deep/SKILL.md"),
        "---\nname: deep-skill\n---\n",
    );
    write(
        &root.join("node_modules/pkg/SKILL.md"),
        "---\nname: ignored\n---\n",
    );
    write(&root.join(".git/SKILL.md"), "---\nname: ignored\n---\n");
    write(&root.join("readme.md"), "not a skill");

    let found = find_skill_files(&root);
    let names: Vec<String> = found
        .iter()
        .map(|path| {
            path.strip_prefix(&root)
                .unwrap()
                .to_string_lossy()
                .replace('\\', "/")
        })
        .collect();
    assert_eq!(
        names,
        vec!["SKILL.md".to_string(), "nested/deep/SKILL.md".to_string()]
    );

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn scan_builds_cards_with_metadata_version_and_tags() {
    let root = test_tmp_dir("skills-cards");
    write(
        &root.join("skills/review/SKILL.md"),
        "---\nname: code-review\ndescription: 审查改动并给出风险清单。\nmetadata:\n  version: 1.2.0\nlicense: MIT\ntags:\n  - review\n  - git\n---\n# 用法\n",
    );
    write(
        &root.join("skills/no-meta/SKILL.md"),
        "---\ndescription: 只有描述。\n---\n",
    );
    write(&root.join("skills/no-meta/extra.md"), "x");

    let source = source("demo", "local", root.to_str().unwrap());
    let cards = scan_source(&source, "abc1234");
    assert_eq!(cards.len(), 2);

    let review = cards
        .iter()
        .find(|card| card.name == "code-review")
        .unwrap();
    assert_eq!(review.version, "1.2.0");
    assert_eq!(review.license, "MIT");
    assert_eq!(review.tags, vec!["review".to_string(), "git".to_string()]);
    assert!(review.spec_ok);
    assert_eq!(review.rel_path, "skills/review");
    assert_eq!(review.source_name, "demo");

    let no_meta = cards.iter().find(|card| card.name == "no-meta").unwrap();
    assert_eq!(no_meta.version, "abc1234");
    assert_eq!(no_meta.summary, "只有描述。");
    assert_eq!(no_meta.file_count, 2);
    assert!(!no_meta.spec_ok);

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn local_source_scan_uses_the_directory_as_root() {
    let root = test_tmp_dir("skills-local");
    write(
        &root.join("demo/SKILL.md"),
        "---\nname: local-skill\ndescription: 本地目录里的技能。\n---\n",
    );
    let source = source("local-demo", "local", root.to_str().unwrap());
    let cards = scan_source(&source, "");
    assert_eq!(cards.len(), 1);
    assert_eq!(cards[0].name, "local-skill");
    assert_eq!(cards[0].source_kind, "local");
    assert_eq!(cards[0].version, "");

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn slug_and_name_derivation_are_stable() {
    assert_eq!(slug("Code Review!"), "code-review");
    assert_eq!(slug("技能 集合"), "技能-集合");
    assert_eq!(slug("///"), "source");
    assert_eq!(derive_name("https://github.com/acme/skills.git"), "skills");
    assert_eq!(derive_name("C:/repo/skills/"), "skills");
}

#[test]
fn store_round_trips_sources() {
    let root = test_tmp_dir("skills-store");
    let dir = root.join("data");
    fs::create_dir_all(&dir).unwrap();
    let sources = vec![SkillSource {
        id: "acme".to_string(),
        name: "acme".to_string(),
        url: "https://example.com/acme.git".to_string(),
        branch: "main".to_string(),
        subdir: "skills".to_string(),
        added_at: "2026-01-01T00:00:00+00:00".to_string(),
        kind: "remote".to_string(),
    }];
    fs::write(
        dir.join("skills.json"),
        serde_json::to_string_pretty(&StoreData {
            sources: sources.clone(),
        })
        .unwrap(),
    )
    .unwrap();
    let loaded = read_store(&dir.join("skills.json"));
    assert_eq!(loaded.len(), 1);
    assert_eq!(loaded[0].url, sources[0].url);
    assert_eq!(loaded[0].subdir, "skills");
    assert_eq!(loaded[0].kind, "remote");

    // 旧清单没有 kind 字段时默认按远端处理。
    fs::write(
        dir.join("skills.json"),
        r#"{"sources":[{"id":"old","name":"old","url":"https://example.com/old.git"}]}"#,
    )
    .unwrap();
    let legacy = read_store(&dir.join("skills.json"));
    assert_eq!(legacy[0].kind, "remote");

    let _ = fs::remove_dir_all(&root);
}

fn git_available() -> bool {
    Command::new("git")
        .arg("--version")
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .map(|status| status.success())
        .unwrap_or(false)
}

fn git(dir: &Path, args: &[&str]) {
    let status = Command::new("git")
        .current_dir(dir)
        .args(["-c", "user.name=test", "-c", "user.email=test@example.com"])
        .args(args)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .expect("git 必须可运行");
    assert!(status.success(), "git {args:?} 失败");
}

#[test]
fn git_clone_pull_and_scan_end_to_end() {
    if !git_available() {
        return; // 没有 git 的机器跳过
    }
    let root = test_tmp_dir("skills-git");
    let repo = root.join("repo");
    fs::create_dir_all(&repo).unwrap();
    git(&repo, &["init", "-b", "main"]);
    write(
        &repo.join("SKILL.md"),
        "---\nname: demo-skill\ndescription: 从 git 仓库读出来的技能。\nversion: 0.3.0\n---\n",
    );
    git(&repo, &["add", "."]);
    git(&repo, &["commit", "-m", "init"]);

    let work = root.join("work");
    fs::create_dir_all(&work).unwrap();
    let clone = Command::new("git")
        .current_dir(&work)
        .args(["clone", "--depth", "1"])
        .arg(&repo)
        .arg("checkout")
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .unwrap();
    assert!(clone.success());

    let commit = head_commit(&work.join("checkout"));
    assert!(!commit.is_empty());
    let source = source("local", "local", work.join("checkout").to_str().unwrap());
    let cards = scan_source(&source, &commit);
    assert_eq!(cards.len(), 1);
    assert_eq!(cards[0].name, "demo-skill");
    assert_eq!(cards[0].version, "0.3.0");
    assert!(cards[0].spec_ok);

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn sync_into_clones_then_pulls() {
    if !git_available() {
        return;
    }
    let root = test_tmp_dir("skills-sync");
    let repo = root.join("repo");
    fs::create_dir_all(&repo).unwrap();
    git(&repo, &["init", "-b", "main"]);
    write(
        &repo.join("SKILL.md"),
        "---\nname: synced\ndescription: 第一版。\n---\n",
    );
    git(&repo, &["add", "."]);
    git(&repo, &["commit", "-m", "init"]);

    let target = root.join("clone");
    let source = source("t", "remote", repo.to_str().unwrap());
    let lines = sync_into(&source, &target).expect("clone 应成功");
    assert!(target.join("SKILL.md").is_file());
    assert!(!lines.is_empty(), "应该返回 git 输出行");

    write(
        &repo.join("SKILL.md"),
        "---\nname: synced\ndescription: 第二版。\n---\n",
    );
    git(&repo, &["add", "."]);
    git(&repo, &["commit", "-m", "second"]);
    sync_into(&source, &target).expect("pull 应成功");
    let content = fs::read_to_string(target.join("SKILL.md")).unwrap();
    assert!(content.contains("第二版"), "pull 后应看到新内容");

    let _ = fs::remove_dir_all(&root);
}
