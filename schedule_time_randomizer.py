"""
为日程时间戳添加随机性，避免 LLM 每天输出相同时间模板
"""
import re
import random


def randomize_schedule_times(schedule: str, schedule_prompt: str, schedule_details: list) -> tuple[str, str, list]:
    """
    替换日程中的时间戳为随机值，保持时段分布合理

    Args:
        schedule: 中文日程，格式 "HH:mm 活动\\nHH:mm 活动\\n..."
        schedule_prompt: 英文日程，格式同上
        schedule_details: 结构化日程明细数组

    Returns:
        (新的 schedule, 新的 schedule_prompt, 新的 schedule_details)
    """
    # 解析原始时间
    original_times = []
    for line in schedule.splitlines():
        match = re.match(r'\s*(\d{1,2}):(\d{2})\s+(.+)', line)
        if match:
            hour = int(match.group(1))
            minute = int(match.group(2))
            original_times.append((hour, minute))

    if not original_times:
        return schedule, schedule_prompt, schedule_details

    # 按时段分配新时间
    new_times = _generate_varied_times(len(original_times), original_times)

    # 替换 schedule 中的时间
    new_schedule_lines = []
    time_idx = 0
    for line in schedule.splitlines():
        match = re.match(r'\s*(\d{1,2}):(\d{2})\s+(.+)', line)
        if match and time_idx < len(new_times):
            new_hour, new_min = new_times[time_idx]
            activity = match.group(3)
            new_schedule_lines.append(f"{new_hour:02d}:{new_min:02d} {activity}")
            time_idx += 1
        else:
            new_schedule_lines.append(line)

    # 替换 schedule_prompt 中的时间
    new_prompt_lines = []
    time_idx = 0
    for line in schedule_prompt.splitlines():
        match = re.match(r'\s*(\d{1,2}):(\d{2})\s+(.+)', line)
        if match and time_idx < len(new_times):
            new_hour, new_min = new_times[time_idx]
            activity = match.group(3)
            new_prompt_lines.append(f"{new_hour:02d}:{new_min:02d} {activity}")
            time_idx += 1
        else:
            new_prompt_lines.append(line)

    # 替换 schedule_details 中的时间
    new_details = []
    for idx, detail in enumerate(schedule_details):
        if idx < len(new_times):
            new_detail = dict(detail)
            new_hour, new_min = new_times[idx]
            new_detail['time'] = f"{new_hour:02d}:{new_min:02d}"
            new_details.append(new_detail)
        else:
            new_details.append(detail)

    return '\n'.join(new_schedule_lines), '\n'.join(new_prompt_lines), new_details


def _generate_varied_times(count: int, original_times: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """
    根据原始时间的时段分布，生成新的随机时间

    策略：
    - 保持原有的时段顺序（早中午晚）
    - 每个时段内随机生成分钟数（避免整点和固定分钟）
    - 相邻时间至少间隔 30 分钟
    """
    # 将原始时间按时段分组
    time_slots = []
    for hour, minute in original_times:
        if hour < 12:
            period = 'morning'
        elif hour < 14:
            period = 'noon'
        elif hour < 19:
            period = 'afternoon'
        else:
            period = 'evening'
        time_slots.append((period, hour, minute))

    # 为每个时段生成新时间
    new_times = []
    last_total_minutes = 0

    for period, orig_hour, orig_minute in time_slots:
        # 根据时段确定小时范围
        if period == 'morning':
            hour_min, hour_max = 6, 11
        elif period == 'noon':
            hour_min, hour_max = 12, 13
        elif period == 'afternoon':
            hour_min, hour_max = 14, 18
        else:  # evening
            hour_min, hour_max = 19, 23

        # 在该时段内随机选择小时（优先原小时附近）
        if hour_min <= orig_hour <= hour_max:
            # 70% 概率保持原小时，30% 概率在时段内随机
            if random.random() < 0.7:
                new_hour = orig_hour
            else:
                new_hour = random.randint(hour_min, hour_max)
        else:
            new_hour = random.randint(hour_min, hour_max)

        # 随机生成分钟（避免 00 和固定分钟模板）
        # 使用 1-59 分钟之间的随机值，排除整点和过于规整的时间
        minute_candidates = list(range(1, 60))
        # 排除整点和每 15 分钟的整数倍（如 00, 15, 30, 45），让时间看起来更自然
        minute_candidates = [m for m in minute_candidates if m % 15 != 0]
        new_minute = random.choice(minute_candidates)

        # 确保相邻时间至少间隔 30 分钟
        total_minutes = new_hour * 60 + new_minute
        if total_minutes <= last_total_minutes + 30:
            total_minutes = last_total_minutes + random.randint(30, 90)
            new_hour = min(23, total_minutes // 60)
            new_minute = total_minutes % 60

        new_times.append((new_hour, new_minute))
        last_total_minutes = new_hour * 60 + new_minute

    return new_times
