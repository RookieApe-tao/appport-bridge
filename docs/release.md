# 发布流程

两条路：**手动 twine（首发走这条）** 和 **GitHub Actions trusted publishing（绑定后自动）**。

## 0. 发布前检查

```powershell
.venv\Scripts\python.exe -m pytest -q          # 离线套件应全绿
.venv\Scripts\python.exe -m ruff check src tests
```

版本号有**两处**必须一致（`tests/test_smoke.py` 会校验）：

- `src/appport_bridge/__init__.py` 的 `__version__`
- `pyproject.toml` 的 `[project] version`

改完版本后刷新一次 editable 元数据，否则 `appport-bridge -V` 读到的还是旧版本：

```powershell
.venv\Scripts\python.exe -m pip install -e . --no-deps --no-build-isolation -q
appport-bridge -V
```

## 1. 构建

```powershell
.venv\Scripts\python.exe -m pip install --upgrade build twine
.venv\Scripts\python.exe -m build
.venv\Scripts\python.exe -m twine check dist/*
```

产物：`dist/appport_bridge-<ver>-py3-none-any.whl` 与 `dist/appport_bridge-<ver>.tar.gz`。

## 2. 首发：手动 twine

```powershell
.venv\Scripts\python.exe -m twine upload dist/*
```

需要 `~/.pypirc` 或 `TWINE_USERNAME=__token__` + `TWINE_PASSWORD=pypi-...`。
先用 TestPyPI 试一次更稳：

```powershell
.venv\Scripts\python.exe -m twine upload --repository testpypi dist/*
```

## 3. 绑定后：tag 触发自动发布

`.github/workflows/release.yml` 已经写好 trusted publishing 模板：

1. 在 PyPI 的 *Publishing* 页面添加 trusted publisher：
   - owner: `RookieApe-tao`，repository: `appport-bridge`
   - workflow: `release.yml`，environment: `pypi`
2. 在仓库 Settings → Environments 建一个叫 `pypi` 的环境（可加必需 reviewer）。
3. 之后跑 `Actions → Release → Run workflow`，勾上 `publish` 即可自动发布；
   也可以把 `release.yml` 里 `publish` job 的 `if:` 删掉，让每次推 `v*` tag 都自动发。

`release.yml` 会先校验 tag 与 `pyproject.toml` 的版本一致，不一致直接失败。

## 4. 打 tag

```powershell
git tag -a v0.5.0 -m "..."      # annotated，说明这一版的要点（tag 名须与 pyproject 版本一致）
git push origin v0.5.0
```
