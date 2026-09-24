# 测试指南：画廊缓存 + 时间随机化

## 前置准备

1. **确认修改已生效**：
   ```bash
   cd /Users/lukai/portrait-gallery
   ls -l schedule_time_randomizer.py  # 应该存在
   grep "randomize_schedule_times" app/scheduler.py  # 应该有两处匹配
   grep "_gallery_entries_cache" app/web_server.py  # 应该有多处匹配
   ```

2. **备份当前数据**（如果还没做）：
   ```bash
   cp data/schedule_data.json data/schedule_data.json.backup.$(date +%Y%m%d_%H%M%S)
   ```

## 测试一：画廊加载性能（H1 修复）

### 步骤

1. **启动服务**：
   ```bash
   cd /Users/lukai/portrait-gallery
   ./app/run_launch.sh
   ```
   
   或者用你平时的启动脚本。

2. **首次加载画廊**：
   ```bash
   # 在另一个终端
   curl -s http://localhost:18889/api/gallery | jq '.entries | length'
   ```
   
   查看服务日志，应该看到：
   ```
   Gallery entries cache miss, loading from disk
   ```

3. **再次加载画廊**（测试缓存命中）：
   ```bash
   curl -s http://localhost:18889/api/gallery | jq '.entries | length'
   ```
   
   查看服务日志，应该看到：
   ```
   Gallery entries cache hit (schedule sig=... metadata sig=...)
   ```

4. **修改数据触发缓存失效**：
   ```bash
   # 模拟修改（添加一个空格后删除，触发 mtime 改变）
   touch data/schedule_data.json
   
   # 再次请求
   curl -s http://localhost:18889/api/gallery | jq '.entries | length'
   ```
   
   日志应该再次显示 "cache miss"。

### 预期结果

- **首次加载**：正常速度，日志显示 "cache miss"
- **后续加载**：明显更快（尤其画廊有 100+ 张图时），日志显示 "cache hit"
- **文件修改后**：自动失效，重新加载

### 性能对比（参考）

假设画廊有 200 张图片：
- **修复前**：每次请求 ~400 次 syscall（2×JSON read + 200×isfile + 200×stat）= 100-500ms
- **修复后（cache hit）**：2 次 stat（检查 JSON 签名）= 1-5ms

---

## 测试二：主题日时间随机化

### 步骤

1. **生成新的主题日**：
   
   方式 A - 通过 Web UI：
   - 打开 http://localhost:18889
   - 登录（用户名密码在 `data/gallery_auth.json`）
   - 点击「重新生成今日日程」或等待定时任务触发
   
   方式 B - 通过 API：
   ```bash
   curl -X POST http://localhost:18889/api/schedule/regenerate \
     -H "Content-Type: application/json" \
     -d '{"date": "2026-09-13"}'
   ```

2. **查看生成的时间戳**：
   ```bash
   cat data/schedule_data.json | jq '.["2026-09-13"].schedule_details'
   ```
   
   或者直接在 Web UI 查看日程。

3. **多次生成，对比时间戳**：
   ```bash
   # 生成第一天
   curl -X POST http://localhost:18889/api/schedule/regenerate \
     -H "Content-Type: application/json" \
     -d '{"date": "2026-09-14"}'
   
   # 生成第二天
   curl -X POST http://localhost:18889/api/schedule/regenerate \
     -H "Content-Type: application/json" \
     -d '{"date": "2026-09-15"}'
   
   # 对比两天的时间戳
   cat data/schedule_data.json | jq '.["2026-09-14"].schedule_details, .["2026-09-15"].schedule_details'
   ```

### 预期结果

- **时间戳不再固定**：不应该看到连续多天都是 "08:12", "10:27", "12:43", "15:42", "20:17", "22:11"
- **时间分布合理**：
  - 早上活动在 7:00-10:00
  - 中午活动在 11:00-14:00  
  - 下午活动在 14:00-18:00
  - 晚上活动在 18:00-23:00
- **时间自然**：避开整点（不会是 09:00, 10:00），避开 15 分钟倍数（不会是 09:15, 09:30）
- **相邻间隔合理**：同一天内相邻活动至少间隔 30 分钟

### 示例对比

**修复前**（所有主题日时间一样）：
```json
{
  "2026-09-08": {
    "theme": "太空探索日",
    "schedule_details": [
      {"time": "08:12", "activity": "抵达太空港入口..."},
      {"time": "10:27", "activity": "在太空舱漫步..."},
      {"time": "12:43", "activity": "在星际餐厅品尝..."}
    ]
  },
  "2026-09-09": {
    "theme": "雨天书店",
    "schedule_details": [
      {"time": "08:12", "activity": "抵达书店入口..."},
      {"time": "10:27", "activity": "在书架间漫步..."},
      {"time": "12:43", "activity": "在咖啡角品尝..."}
    ]
  }
}
```

**修复后**（每天时间都不同）：
```json
{
  "2026-09-13": {
    "theme": "海底探险",
    "schedule_details": [
      {"time": "08:23", "activity": "抵达潜水中心..."},
      {"time": "10:51", "activity": "在珊瑚礁区观察..."},
      {"time": "12:18", "activity": "在海底餐厅用餐..."}
    ]
  },
  "2026-09-14": {
    "theme": "森林徒步",
    "schedule_details": [
      {"time": "07:42", "activity": "从登山口出发..."},
      {"time": "09:56", "activity": "在溪边休息..."},
      {"time": "13:27", "activity": "在山顶野餐..."}
    ]
  }
}
```

---

## 测试三：完整功能回归

确认修改没有破坏现有功能：

1. **画廊浏览**：打开 Web UI，所有图片正常显示
2. **图片上传**：上传新图片，能正常保存和显示
3. **日程编辑**：手动修改某天的日程，保存后能正常显示
4. **定时生图**：等待定时任务触发（查看 config.yaml 里的 schedule_time 配置），确认能正常生成并发送图片
5. **群聊功能**：如果配置了群聊，发送消息能正常回复

---

## 日志查看技巧

### 实时查看日志
```bash
tail -f /path/to/your/log/file.log
```

或者如果日志输出到 stdout：
```bash
# 在启动服务的终端查看
```

### 关键日志标记

**画廊缓存相关**：
- ✅ `Gallery entries cache hit` - 缓存命中（性能优化生效）
- ℹ️ `Gallery entries cache miss` - 缓存未命中（首次加载或数据已更新）

**时间随机化相关**：
- ℹ️ `Randomized X schedule times` - 成功随机化了 X 个活动的时间

**如果看到错误**：
- ❌ `ImportError: No module named 'schedule_time_randomizer'` - 说明导入路径有问题
- ❌ `KeyError` 在 randomize 相关代码 - 说明日程格式不符合预期

---

## 如果遇到问题

### 问题 1：服务启动失败，提示找不到 schedule_time_randomizer

**原因**：模块导入路径问题

**解决方案**：
```bash
# 确认文件在正确位置
ls -l /Users/lukai/portrait-gallery/schedule_time_randomizer.py

# 检查 scheduler.py 的导入代码
grep -A 2 "sys.path.insert" /Users/lukai/portrait-gallery/app/scheduler.py
```

应该看到：
```python
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from schedule_time_randomizer import randomize_schedule_times
```

### 问题 2：画廊加载很慢，看不到 cache hit 日志

**可能原因**：
1. 日志级别设置太高，没显示 info 级别日志
2. 缓存代码没生效

**检查方法**：
```bash
# 查看 web_server.py 是否包含缓存代码
grep -n "_gallery_entries_cache" /Users/lukai/portrait-gallery/app/web_server.py
```

应该看到至少 4-5 处匹配（__init__, _load_all_entries 等）

### 问题 3：时间还是重复的

**可能原因**：
1. 定时任务没重启，用的还是旧代码
2. 生成的是旧数据的缓存

**解决方案**：
```bash
# 完全重启服务（杀掉所有相关进程）
pkill -f "python.*main.py"

# 删除旧的日程数据（可选，谨慎操作）
# rm data/schedule_data.json

# 重新启动
./app/run_launch.sh
```

---

## 成功标准

✅ **画廊性能优化成功**：
- 第二次及之后的画廊加载明显更快
- 日志显示 "cache hit"
- 修改 JSON 文件后缓存正确失效

✅ **时间随机化成功**：
- 连续多天的主题日时间戳各不相同
- 时间分布在合理的时段内
- 没有固定的 08:12/10:27/12:43 模式

✅ **无副作用**：
- 所有现有功能正常工作
- 没有新的错误日志
- 图片生成和发送正常

---

## 下一步

测试通过后，可以继续修复其他高严重度问题（参考 `FIXES_SUMMARY.md`）：
- H2: LLM 调用链同步阻塞
- H3: LLM 错误被吞掉
- H4: 文件锁用错模式
- H5: plugin_config.json 锁错文件
- M1: asyncio.create_task 结果未保存
- M2: rebuild_photo_jobs 返回旧数据

或者先清理环境问题（E1-E4）。
