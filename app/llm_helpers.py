"""LLM 相关辅助函数"""
import json
import logging
import random
import re
from datetime import date, timedelta
from typing import Optional

logger = logging.getLogger(__name__)


def model_unavailable(detail: str) -> bool:
    """检查 LLM API 错误是否表示模型不可用"""
    lower = str(detail or "").lower()
    return any(
        marker in lower
        for marker in (
            "model not found",
            "model_not_found",
            "entity was not found",
            "requested entity was not found",
            '"status": "not_found"',
            '"status":"not_found"',
            "unknown model",
            "unsupported model",
            "invalid model",
            "does not exist",
            "not exist",
            "no permission",
            "permission denied",
            "unauthorized",
            "forbidden",
        )
    )


def extract_llm_response_text(raw_data, choice_extractor=None) -> str:
    """从标准 JSON 或强制 SSE 流式响应中提取助手文本内容。"""
    if isinstance(raw_data, dict):
        choices = raw_data.get("choices")
        if isinstance(choices, list) and choices:
            if callable(choice_extractor):
                return str(choice_extractor(choices[0]) or "")
            msg = choices[0].get("message") if isinstance(choices[0], dict) else None
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                return msg["content"]
        return ""

    text = str(raw_data or "").strip()
    if not text:
        return ""

    if text.startswith("{"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return extract_llm_response_text(parsed, choice_extractor)
        except Exception:
            pass

    if "data:" not in text:
        return ""

    parts: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("data:"):
            continue
        payload_text = line[5:].strip()
        if not payload_text or payload_text == "[DONE]":
            continue
        try:
            chunk = json.loads(payload_text)
        except Exception:
            continue
        if not isinstance(chunk, dict):
            continue
        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        first = choices[0]
        if not isinstance(first, dict):
            continue
        delta = first.get("delta")
        if isinstance(delta, dict):
            piece = delta.get("content")
            if isinstance(piece, str) and piece:
                parts.append(piece)
                continue
            if isinstance(piece, list):
                for item in piece:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        parts.append(item["text"])
                continue
        if callable(choice_extractor):
            extracted = str(choice_extractor(first) or "")
            if extracted:
                parts.append(extracted)
    return "".join(parts)


class ThemeDayTracker:
    """主题日去重跟踪器 - 避免短期内重复相同主题"""

    def __init__(self, window_days: int = 14):
        """
        Args:
            window_days: 去重窗口，最近 N 天内的主题不能重复
        """
        self.window_days = window_days
        self._recent_themes: dict[str, date] = {}  # theme -> last_used_date

    def record_theme(self, theme: str, used_date: Optional[date] = None):
        """记录主题使用"""
        if not theme:
            return
        normalized = self._normalize(theme)
        self._recent_themes[normalized] = used_date or date.today()
        self._cleanup_old()

    def is_available(self, theme: str, check_date: Optional[date] = None) -> bool:
        """检查主题是否可用（未在窗口期内使用过）"""
        if not theme:
            return True
        normalized = self._normalize(theme)
        if normalized not in self._recent_themes:
            return True
        last_used = self._recent_themes[normalized]
        check = check_date or date.today()
        return (check - last_used).days >= self.window_days

    def snapshot(self) -> dict[str, date]:
        """Copy of the process-local theme -> last-used-date map (read only)."""
        return dict(self._recent_themes)

    def get_recent_themes(self, days: int = 30) -> list[str]:
        """获取最近 N 天使用过的主题列表（用于生成提示时排除）"""
        cutoff = date.today() - timedelta(days=days)
        return [
            theme for theme, used_date in self._recent_themes.items()
            if used_date >= cutoff
        ]

    def select_random_theme(self, pool: list[str], check_date: Optional[date] = None) -> str:
        """从池中选择一个可用的主题（优先未使用的，否则最久未用的）"""
        if not pool:
            return ""

        check = check_date or date.today()

        # 优先：完全未使用过的
        unused = [t for t in pool if self._normalize(t) not in self._recent_themes]
        if unused:
            return random.choice(unused)

        # 次优：窗口期外的
        available = [t for t in pool if self.is_available(t, check)]
        if available:
            return random.choice(available)

        # 兜底：选最久未用的
        sorted_by_age = sorted(
            pool,
            key=lambda t: self._recent_themes.get(self._normalize(t), date.min)
        )
        return sorted_by_age[0]

    def _normalize(self, theme: str) -> str:
        """规范化主题名（去除空格、主题日后缀等）"""
        return theme.strip().replace("主题日", "").replace("体验日", "").replace(" ", "")

    def _cleanup_old(self):
        """清理过期记录"""
        cutoff = date.today() - timedelta(days=self.window_days * 2)
        self._recent_themes = {
            k: v for k, v in self._recent_themes.items() if v >= cutoff
        }


async def generate_creative_theme(
    llm_caller,
    recent_themes: list[str],
    fallback_pool: list[str],
) -> str:
    """
    调用 LLM 生成全新的创意主题日

    Args:
        llm_caller: 异步 LLM 调用函数 (prompt, model, temperature, max_tokens) -> response_text
        recent_themes: 最近使用过的主题（用于避免重复）
        fallback_pool: 兜底主题池（LLM 失败时使用）

    Returns:
        生成的主题文本（如"民国旗袍茶馆体验日"）
    """
    recent_list = "、".join(recent_themes[-10:]) if recent_themes else "无"

    prompt = f"""你是一个创意策划师，请随机生成一个适合成年女性体验的「主题日」名称。

要求：
1. 主题应该是具体的、有画面感的体验场景（如"海岸皮划艇探索日"、"现代美术馆策展日"）
2. 避免抽象概念（不要"学习日"、"放松日"这种）
3. 可以是历史时期、文化场景、职业体验、探险主题、艺术风格等
4. 适合拍摄真实感照片，不要过于幻想或危险的主题
5. 避免与这些最近用过的主题重复：{recent_list}

直接输出主题名称，10字以内，格式如"XX主题日"或"XX体验日"。

示例输出：
- 山间溪谷徒步日
- 陶艺拉坯工坊日
- 天文台观星体验日
- 城市建筑漫游日
- 高山小火车旅行日

现在请生成一个全新的主题："""

    try:
        response = await llm_caller(
            prompt=prompt,
            model=None,  # 使用默认模型
            temperature=0.9,
            max_tokens=50,
        )

        if not response:
            logger.warning("LLM 生成主题返回空，使用兜底池")
            return random.choice(fallback_pool)

        # 提取主题文本（清理多余内容）
        theme = response.strip()

        # 尝试从多种格式中提取
        # 1. JSON 格式
        if theme.startswith("{") or theme.startswith("["):
            try:
                data = json.loads(theme)
                if isinstance(data, dict):
                    theme = data.get("theme", "") or data.get("name", "") or theme
                elif isinstance(data, list) and data:
                    theme = data[0]
            except json.JSONDecodeError:
                pass

        # 2. 带引号或前缀的格式
        for pattern in [
            r'[「『"\'](.*?)[」』"\']',
            r'主题[：:]\s*(.+)',
            r'输出[：:]\s*(.+)',
            r'^[-•\*]\s*(.+)',
        ]:
            match = re.search(pattern, theme)
            if match:
                theme = match.group(1).strip()
                break

        # 3. 清理多余文字
        theme = re.sub(r'(示例|输出|生成|建议|推荐)[：:].*', '', theme)
        theme = re.sub(r'\n.*', '', theme)  # 只取第一行
        theme = theme.strip('。，、；：！？.,;:!? \n\t')

        # 验证格式
        if len(theme) > 20 or len(theme) < 4:
            logger.warning("生成的主题长度异常: %s，使用兜底池", theme)
            return random.choice(fallback_pool)

        # 确保包含"日"字结尾
        if not theme.endswith("日"):
            if "体验" in theme or "主题" in theme:
                theme = theme.rstrip("日") + "日"
            else:
                theme = theme + "主题日"

        logger.info("LLM 生成新主题: %s", theme)
        return theme

    except Exception as e:
        logger.error("LLM 生成主题失败: %s，使用兜底池", e, exc_info=True)
        return random.choice(fallback_pool)
