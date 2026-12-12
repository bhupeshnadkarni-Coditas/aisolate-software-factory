"""pnpm workspace (apps/api + apps/web): the Sunset pack and the import checks look inside the workspace
packages, and the design system's package name is read from the repo, never from the factory's files."""
import json

from factory import preflight, standards
from factory.scout import scout
from factory.shell import detect_test_cmd


def _ws(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"name": "root", "private": True}))
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (tmp_path / "pnpm-workspace.yaml").write_text("packages: ['apps/*']\n")
    web = tmp_path / "apps" / "web"
    (web / "src").mkdir(parents=True)
    (web / "package.json").write_text(json.dumps({"name": "@app/web", "dependencies": {"react": "19", "@acme/sunset-ui": "1"}}))
    (tmp_path / "apps" / "api").mkdir(parents=True)
    (tmp_path / "apps" / "api" / "package.json").write_text(json.dumps({"name": "@app/api", "dependencies": {"fastify": "5"}}))
    agents = web / "node_modules" / "@acme" / "sunset-ui" / "agents"
    agents.mkdir(parents=True)
    (agents / "global.md").write_text("# Sunset\n## The rules, in one line each\n- never restyle a Sunset component\n")
    (agents / "llms.txt").write_text("Sunset agent rules: use Card for panels.\n")
    (web.parent.parent / "node_modules").mkdir()
    return tmp_path


def test_sunset_pack_and_imports_work_in_a_pnpm_workspace(tmp_path):
    repo = _ws(tmp_path)
    assert detect_test_cmd(repo).startswith("pnpm")
    assert standards.sunset_package(repo) == "@acme/sunset-ui"
    packs = standards.load_packs({"standards": ["standards/sunset-ui.yaml"]}, repo)
    assert [p.name for p in packs] == ["sunset-ui"] and packs[0].raw["package"] == "@acme/sunset-ui"
    text = packs[0].coder_text(repo)
    assert "never restyle" in text and "use Card for panels" in text
    known = preflight.installed_js_packages(repo)
    assert {"react", "@acme/sunset-ui", "fastify", "@app/web"} <= known
    assert preflight.package_root(repo, "@acme/sunset-ui").exists()


def test_no_sunset_in_the_repo_means_no_pack(tmp_path, monkeypatch):
    monkeypatch.setenv("SUNSET_PACKAGE", "@x/sunset-ui")
    (tmp_path / "package.json").write_text(json.dumps({"name": "plain", "dependencies": {"react": "19"}}))
    assert standards.sunset_package(tmp_path) == ""
    assert standards.load_packs({"standards": ["standards/sunset-ui.yaml"]}, tmp_path) == []


def test_auto_commands_come_from_the_repo(tmp_path):
    from factory import autodetect
    repo = _ws(tmp_path)
    (repo / "package.json").write_text(json.dumps({"name": "root", "scripts": {
        "test": "vitest", "typecheck": "tsc -b", "build": "pnpm -r build", "db:migrate": "drizzle-kit migrate",
        "db:seed": "tsx seed.ts"}}))
    (repo / "docker-compose.yml").write_text("services: {}\n")
    cfg = {"target": {"test_cmd": "auto", "check_cmd": "auto", "build_cmd": "auto", "lint_cmd": "auto",
                      "setup_cmd": "auto"}, "services": {"up": "auto"}}
    autodetect.apply(cfg, repo)
    t = cfg["target"]
    assert t["test_cmd"] == "pnpm test" and t["check_cmd"] == "pnpm run typecheck" and t["build_cmd"] == "pnpm run build"
    assert t["lint_cmd"] == "pnpm -r --if-present lint"
    assert t["setup_cmd"] == "pnpm install --frozen-lockfile || pnpm install && pnpm run db:migrate && pnpm run db:seed"
    assert cfg["services"]["up"] == "docker compose up -d --wait"
    assert autodetect.is_url("https://github.com/org/app") and autodetect.is_url("org/app")
    assert not autodetect.is_url("playground/problem") and not autodetect.is_url(str(repo))


def test_pnpm_recursive_output_parses_like_one_package(tmp_path, monkeypatch):
    from factory import shell
    out = ("apps/api test:  Test Files  1 passed (1)\napps/api test:       Tests  3 passed (3)\n"
           "apps/web test:  FAIL  src/NotesList.test.tsx > shows each note\n"
           "apps/web test:  Test Files  1 failed (1)\napps/web test:       Tests  1 failed | 1 passed (2)\n")
    monkeypatch.setattr(shell, "run", lambda cmd, repo, timeout=0: shell.CmdResult(1, out))
    r = shell.run_tests("pnpm test", tmp_path)
    assert (r.passed, r.failed) == (4, 1)
    from factory.gates import failing_test_names
    assert any("NotesList.test.tsx" in n for n in failing_test_names(r.output))


def test_brief_knows_which_package_a_test_belongs_to(tmp_path):
    import subprocess
    repo = _ws(tmp_path)
    (repo / "apps" / "api" / "test").mkdir()
    (repo / "apps" / "api" / "test" / "notes.test.ts").write_text("it('x', () => {})\n")
    (repo / "apps" / "web" / "src" / "List.test.tsx").write_text("it('y', () => {})\n")
    (repo / ".gitignore").write_text("node_modules/\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    b = scout(repo, None)
    assert b.test_packages == ["apps/api", "apps/web"]
    vis, _ = b.acceptance_paths()
    assert b.package_of(vis) in ("apps/api", "apps/web") and b.package_of("README.md") == ""


def test_serve_and_e2e_come_from_the_repo(tmp_path):
    from factory import autodetect
    repo = _ws(tmp_path)
    (repo / "apps" / "web" / "vite.config.ts").write_text("export default { server: { port: 5180 } }\n")
    (repo / "package.json").write_text(json.dumps({"name": "root", "scripts": {"dev": "concurrently api web",
                                                                               "test:e2e": "playwright test"}}))
    d = autodetect.detect(repo)
    assert d["serve_cmd"] == "pnpm run dev" and d["serve_url"] == "http://localhost:5180"
    assert d["e2e_cmd"] == "pnpm run test:e2e"
    (repo / "package.json").write_text(json.dumps({"name": "root", "scripts": {}}))
    (repo / "apps" / "web" / "package.json").write_text(json.dumps({"name": "@app/web", "scripts": {"dev": "vite"}}))
    d = autodetect.detect(repo)
    assert d["serve_cmd"] == "pnpm --filter @app/web dev" and d["e2e_cmd"] == ""


def test_ui_check_without_a_way_to_start_the_app_is_skipped_not_a_blocker(tmp_path):
    from types import SimpleNamespace
    from factory import quality
    ev = []
    ctx = SimpleNamespace(cfg={"ui": {}, "target": {"serve_cmd": "", "serve_url": "", "e2e_cmd": ""}},
                          req={"is_ui": True}, last=None, tasks=[],
                          run=SimpleNamespace(event=lambda s, m: ev.append(m), set_task=lambda *a: None))
    quality.st_ui_check(ctx)
    assert "skipped" in ev[-1]
