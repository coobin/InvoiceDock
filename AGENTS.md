# AGENTS.md — InvoiceDock · 票舱

面向中国电子发票的自托管工作台：IMAP/手动上传归集 → 税务发票云识别查验（优先）→ 本地 OCR/LLM 兜底 → 人工复核 → 台账导出与打印。公开仓库，Apache-2.0。

## 项目结构

- `app/main.py`：FastAPI 入口；`app/config.py` 配置（pydantic-settings）；`app/models.py` / `app/db.py`：SQLAlchemy + SQLite WAL
- `app/services/`：邮件采集、提取、查验、导出、配额、通知等业务服务
- `app/templates/`、`app/static/`：Jinja2 服务端渲染页面
- `tests/`：pytest（`asyncio_mode=auto`），`tests/fixtures/` 只放合成样本
- `docs/`：`ARCHITECTURE.md`、`DEPLOYMENT.md`、`ROADMAP.md`，改动架构或部署时同步更新

## 常用命令

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
uvicorn app.main:app --reload --port 8000
```

## 测试与校验（与 CI 一致，提交前全部通过）

```bash
ruff check app tests
pytest
pip-audit --strict --requirement requirements.txt
docker build -t invoicedock-ci .
```

## 代码风格

- Python ≥ 3.11，ruff（行宽 100，规则 E/F/I/B/UP）。
- 新增配置项必须同时更新 `.env.example` 与 README；新增依赖说明许可证和必要性。
- 新功能/修复必须补测试：解析变体、安全限制、冲突语义、回归用例。

## 业务红线

- 严格区分三种状态：`verified`（服务商/税务查验）、`consistent`（OCR 与 LLM 一致）、`reviewed`（人工复核）。不得把“双源一致”标成“官方验真”，不得悄悄改变这些语义。
- 所有数据（发票、邮箱、任务、指纹、查验缓存）按用户隔离；普通成员只能访问自己的数据，新增查询必须带用户维度过滤。
- 打印排版生成新 PDF，绝不改写原件；原文件、处理结果与人工修改都要留痕。
- 对外 URL 抓取必须经过已有的 SSRF/私网限制；压缩包、OFD 解包必须遵守体积与数量上限。

## 安全

- 永远不要提交真实发票、邮箱凭据、税号、Token、模型 Key；`.env` 不入库。
- 环境变量中的非空凭据优先于数据库配置且不落库，保持这一行为。
- 本地 `audit.md` 是安全审计报告（未入库），修改认证、邮件游标、URL 拉取前先读相关条目。

## 提交规范

Conventional Commits（`feat:` / `fix(scope):` / `chore:` / `docs:`），每次提交聚焦单一改动；远端 `git@github.com:coobin/InvoiceDock.git`。
