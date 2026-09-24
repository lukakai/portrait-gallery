# portrait-gallery 清理待办事项

本文件记录了自动化清理过程中因权限或环境限制无法完成的任务，需要手动处理。

## 已完成的自动清理

✅ 修复了重试数组越界风险（`main.py` 和 `web_server.py` 中的 `WECHAT_RETRY_DELAYS_SECONDS` 和 `SEND_RETRY_DELAYS_SECONDS`）
✅ 修复了 `_load_favorite_outfits` 和 `_load_disliked_outfits` 使用 `os.open` + `O_RDONLY` 打开锁文件
✅ 修复了 `_save_photo_job_limit` 使用正确的 `.config.lock` 并调用 `_atomic_replace_text_files`
✅ 在根 `.gitignore` 中补充了 `.venv/` 规则

## 需要手动处理的任务

### 1. 删除死代码文件（无法通过沙箱删除，需要你在本机操作）

```bash
cd /Users/lukai/portrait-gallery
rm -f app/updater.py
rm -f app/zhuzhu/generate_scheduled.py
rm -f app/zhuzhu/dryrun_gitee_v2.py
```

**原因**：
- `app/updater.py`：完全没有被引用，且包含危险的无条件 `git pull` 逻辑
- `app/zhuzhu/generate_scheduled.py`：孤立的入口点，实际生图走的是 `generate.py`
- `app/zhuzhu/dryrun_gitee_v2.py`：开发期调试脚本

### 2. 删除重复的虚拟环境（节省磁盘空间）

```bash
cd /Users/lukai/portrait-gallery
rm -rf venv/
```

**原因**：
- 项目中存在 `.venv/` 和 `venv/` 两个虚拟环境
- 所有启动脚本都使用 `.venv/`，`venv/` 是无人维护的旧快照
- 两者依赖几乎相同，但 `.venv/` 多装了 HTTP/2 支持库，是更新的版本

### 3. 生成依赖锁文件（确保版本可复现）

```bash
cd /Users/lukai/portrait-gallery
.venv/bin/pip freeze > app/requirements.lock.txt
```

**原因**：
- `app/requirements.txt` 全部使用 `>=` 无上限版本
- 当前能跑的组合（aiohttp 3.14.0、apscheduler 3.11.2 等）没有被锁定
- 换机器部署时可能装到不兼容的新版本

### 4. 清理配置文件残留（如果还有的话）

检查并清理这些文件中的脏数据：

```bash
# 检查 data/api_keys_config.json
# 如果里面有 "gitee_url": "wu" 或 "github_proxy": "ht"，改成空字符串 ""

# 检查 data/plugin_config.json
# 如果 gitee_config.api_keys 是 ["w"]，改成 []
```

**注**：这些可能已经被之前清理过了，我尝试修改时发现字符串不匹配。

### 5. 清理历史备份文件（可选）

```bash
cd /Users/lukai/portrait-gallery
rm -f config/config.yaml.bak.20260604
```

**原因**：
- 这是另一台机器/另一个人设的旧模板（用户名 ikirito、角色"猪猪"）
- 与当前配置差异巨大，保留容易引起混淆
- 泄露了另一位用户的本机路径

### 6. 统一启动脚本环境变量（重要）

当前 `scripts/start_gallery.sh` 使用系统 Python 且未设置环境变量，与 `app/run_launch.sh` 不一致。建议：

**选项 A（推荐）**：废弃 `scripts/start_gallery.sh`，统一使用 `app/run_launch.sh`

**选项 B**：修改 `scripts/start_gallery.sh` 使其与 `app/run_launch.sh` 保持一致：
- 使用 `.venv/bin/python` 而非系统 Python
- 设置所有必需的环境变量（`HERMES_PORTRAIT_GALLERY_HOME`、`CONFIG_PATH` 等）

### 7. 推送本地分支到远端（防止数据丢失）

```bash
cd /Users/lukai/portrait-gallery
git push origin fix/schedule-forbidden-caption-pr
git push origin fix/gallery-schedule-forbidden-caption
git push origin backup/pre-v1.3.5-20260716
git push origin backup/pre-v1.3.6-20260718
git push origin backup/pre-v1.3.7-20260724
```

**原因**：
- 当前在 `fix/schedule-forbidden-caption-pr` 分支，不在 `main`
- 所有 fix/backup 分支只存在本地，未推送到 origin
- 磁盘损坏会导致这些改动永久丢失

### 8. 检查敏感文件是否曾入库（可选，安全审计）

```bash
cd /Users/lukai/portrait-gallery
git log --all --full-history -- data/api_keys_config.json data/gallery_auth.json
```

如果有输出，说明这些含密钥的文件曾被提交到 git 历史，需要考虑：
- 轮换所有泄露的 API key 和密码
- 使用 `git filter-repo` 或 `BFG Repo-Cleaner` 从历史中彻底删除

## 安全提示

审查报告中还发现了以下中高严重度问题，但它们在代码逻辑层面，无法通过简单的文件删除修复，需要进一步开发：

- **H1**：`handle_gallery` 每次请求全量读 JSON + stat 所有图片，需要加缓存
- **H2**：`_select_reference_profile` LLM 调用链可能阻塞事件循环，需改成 async
- **M1**：`asyncio.create_task` 结果未保存，任务异常被吞掉，需要加 `add_done_callback`
- **M6**：`image_gen.generate` 的 stdout 解析逻辑有 bug，会把日志误当成输出路径

这些需要单独排期修复。

## 验证清理结果

完成上述手动任务后，可以运行：

```bash
cd /Users/lukai/portrait-gallery
# 检查是否还有重复环境
ls -d venv/ .venv/ 2>/dev/null | wc -l  # 应该只输出 1

# 检查死代码是否已删除
ls app/updater.py app/zhuzhu/generate_scheduled.py app/zhuzhu/dryrun_gitee_v2.py 2>/dev/null | wc -l  # 应该输出 0

# 检查依赖锁文件是否生成
test -f app/requirements.lock.txt && echo "✓ 锁文件已生成" || echo "✗ 锁文件缺失"
```

---

生成时间：2026-09-12
基于审查报告：af86f9df24b79a37a (代码质量) + a90c0ed1fdcaf1ca3 (环境依赖)
