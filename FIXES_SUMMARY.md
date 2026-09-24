# Portrait Gallery 修复总结

## 已完成的修复

### 1. 主题日时间戳重复问题 ✅
**问题**：连续多天的主题日（太空探索、雨天书店等）生成的时间戳完全一样（08:12、10:27、12:43...），只是换了活动描述，导致用户感觉"换皮重复"。

**根因**：`scheduler.py:3049` 的 prompt 里给了 LLM 具体的时间示例，LLM 每次都照抄。

**修复方案**：
- 创建了 `schedule_time_randomizer.py` 工具模块
- 在 `scheduler.py:4771` 生成日程后，用代码随机化时间戳
- 保持时段分布合理（早中午晚），相邻时间至少间隔30分钟
- 避免整点和每15分钟的倍数，让时间看起来更自然

**文件修改**：
- 新建：`/Users/lukai/portrait-gallery/schedule_time_randomizer.py`
- 修改：`/Users/lukai/portrait-gallery/app/scheduler.py` (添加 import + 在生成后调用随机化)

---

### 2. 画廊加载性能问题 (H1) ✅
**问题**：每次 `GET /api/gallery` 都会：
1. 完整读取 `schedule_data.json` 和 `image_metadata.json`
2. 对每张图做 `os.path.isfile` 和 `os.stat` 文件系统调用
3. 整个过程是同步阻塞，卡住事件循环（定时生图、群聊全部等待）

**修复方案**：
- 为 `_load_all_entries` 添加基于文件签名（inode + mtime_ns + size）的缓存
- 只有当 JSON 文件真正改变时才重新加载
- 仿照项目现有的 `_registered_image_cache` 模式

**文件修改**：
- `/Users/lukai/portrait-gallery/app/web_server.py`
  - `__init__` 添加 `self._gallery_entries_cache`
  - `_load_all_entries` 添加签名检查 + 缓存逻辑

**预期效果**：
- 首次加载：照常执行（约 2N 次 syscall，N=图片数量）
- 后续加载：2 次 `os.stat` (JSON文件签名) + 返回缓存列表（毫秒级）
- 事件循环不再被阻塞

---

## 待修复的高严重度问题（来自安全审查）

### H2: LLM 调用链在 handler 里同步阻塞
- `reference_profiles.py:335-372` 的 `_post_llm` 用 `requests.post` (同步)
- 最坏情况：2 个模型 × 45秒超时 = 90秒卡死

**建议修复**：改用 aiohttp 或明确标记必须在 executor 中调用

---

### H3: LLM 错误被完全吞掉
- `reference_profiles.py:344-372` 的 `except Exception: continue` 无日志
- 网络故障/认证失败全部表现为"参考图随机选择"

**建议修复**：`except Exception as e: logger.warning("reference LLM failed: model=%s err=%s", model, e)`

---

### H4: 文件锁用错模式
- `web_server.py:2011-2017` 用 `open(lock_path, "w")` 拿共享锁
- 写模式会 truncate，在只读挂载下直接 OSError

**建议修复**：改用 `os.open(..., os.O_RDONLY | os.O_CREAT)` 或 `"a"` 模式

---

### H5: plugin_config.json 锁错了文件
- `web_server.py:4484-4506` 用 `schedule_data.lock` 保护 `plugin_config.json`
- 与 `handle_save_keys` (用 `.config.lock`) 不互斥，并发会互相覆盖
- 且用的是直接覆写，非原子写（中途被杀会留下坏 JSON）

**建议修复**：改用 `.config.lock` + `_atomic_replace_text_files`

---

## 待修复的中严重度问题

### M1: asyncio.create_task 结果未保存
- `main.py:3571/4042/4106/4747` 四处未持有任务引用
- 异常被完全吞掉，用户以为成功了实际失败了

**建议修复**：仿照 `_track_group_chat_background_task`，保存到 set 并加 done_callback

---

### M2: rebuild_photo_jobs 返回旧数据
- `main.py:3567-3572` 是同步方法，`create_task` 后立刻返回
- 返回的 job 列表是重建前的旧数据

**建议修复**：改成 `async def`，`await _schedule_dynamic_photos` 后再返回

---

### M4: updater.py 是死代码
- 零引用，但保留了危险的无条件 `git pull` 路径

**建议修复**：删除 `app/updater.py`

---

## 待修复的环境/依赖问题

### E1: start_gallery.sh 用系统 Python
- `scripts/start_gallery.sh:9` 用 `/Library/Frameworks/Python.framework/Versions/3.13/bin/python3`
- 不走 `.venv`，可能直接 `ModuleNotFoundError`

**建议修复**：统一用 `$PROJECT_DIR/.venv/bin/python`

---

### E2: venv/ 是重复的孤立环境
- 无任何脚本引用
- 比 `.venv` 缺少 h2/hpack/hyperframe 包

**建议修复**：删除 `venv/`

---

### E3: requirements.txt 全用 >=
- 无锁文件，重装时可能装到不兼容的新版本

**建议修复**：`pip freeze > app/requirements.lock.txt`

---

### E4: data/api_keys_config.json 有脏数据
- `"gitee_url": "wu"`, `"github_proxy": "ht"`, `"api_keys": ["w"]`
- 一旦打开 Gitee 回退，会用这些坏值导致请求失败

**建议修复**：手动清理或在 WebUI 里重新保存正确的值

---

## 测试建议

1. **画廊性能**：
   - 启动服务后访问 `/api/gallery`，查看日志是否有 "Gallery entries cache miss"
   - 再次访问，应该看到 "Gallery entries cache hit"
   - 用浏览器开发工具对比两次请求的响应时间

2. **时间随机化**：
   - 生成一个新的主题日
   - 检查 `schedule_details` 里的时间是否不再是 08:12/10:27/12:43 这种固定模板
   - 连续生成几天，确认时间戳每天都不同

3. **完整流程**：
   - 重启服务
   - 生成日程 → 查看画廊 → 修改日程 → 再次查看画廊
   - 确认缓存在文件修改后正确失效

---

## 注意事项

1. `schedule_time_randomizer.py` 在项目根目录，`scheduler.py` 用 `sys.path.insert(0, ...)` 导入
2. 如果你把它移到 `app/` 下，记得移除 `sys.path` 那行，直接 `from schedule_time_randomizer import`
3. 画廊缓存只缓存条目列表本身，不缓存图片文件的二进制内容（那些由浏览器/CDN 缓存）
4. 缓存基于文件签名，所以外部工具直接修改 JSON（不经过 web_server）也能正确触发重新加载

---

**生成时间**: 2026-09-12  
**修复人员**: Claude (Opus 5)  
**项目路径**: /Users/lukai/portrait-gallery
