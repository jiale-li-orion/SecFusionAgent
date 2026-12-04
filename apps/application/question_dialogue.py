"""Small conversational turns that can be answered from this owned Product session."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from apps.application.question_sessions import QuestionSessionContext


def dialogue_intent(question: str) -> str | None:
    text = question.strip()
    if not text or re.fullmatch(r"[\s?？.。…!！]+", text):  # noqa: RUF001
        return "clarification_needed"
    if re.fullmatch(r"(?:继续|接着|然后呢|继续吧|go on|continue)[!！。.?？]*", text, re.I):  # noqa: RUF001
        return "clarification_needed"
    social = re.sub(r"[\s,.!?，。？！、…]+$", "", text).strip()  # noqa: RUF001
    if re.fullmatch(
        r"(?:好的[，, ]*)?(?:非常|十分|真是|真的|太|特别)?(?:谢谢|多谢|感谢|谢了)"  # noqa: RUF001
        r"(?:你|您)?(?:的)?(?:耐心)?(?:帮忙|帮助|解答|回复|分享|解释|回答|整理)?(?:啦|了|啊|呀)?"
        r"|(?:thanks|thank you)(?: so much| very much| for (?:your |the )?(?:help|answer|reply))?",
        social, re.I,
    ):
        return "conversation_acknowledgement"
    if re.fullmatch(
        r"(?:你好|您好|嗨|早上好|早安|下午好|晚上好|hello|hi|hey|"
        r"good (?:morning|afternoon|evening))",
        social, re.I,
    ):
        return "greeting"
    if re.fullmatch(
        r"(?:(?:你|您)(?:最近|今天|现在)?(?:还)?(?:好(?:吗|么)|好吗|怎么样|好不好)"
        r"|(?:你|您)?(?:现在)?(?:在吗|在么|在不在|忙吗|忙么|忙不忙)"
        r"|how (?:are you|are you doing|have you been)|are you (?:there|busy|okay|ok))"
        r"(?:呀|啊|呢)?", social, re.I,
    ):
        return "social_checkin"
    if (
        re.search(r"刚才|上一(?:轮|条|次)|前面|earlier|previous", text, re.I)
        and re.search(r"引用|出处|链接|哪个.{0,12}页面|cited|link|source", text, re.I)
        and not re.search(
            r"重新|再搜|联网|核实|证明|修复|影响|支持这个结论|可信|"
            r"verify|search again|prove|support",
            text,
            re.I,
        )
    ):
        return "conversation_sources"
    return None


def dialog_language(locale: str | None, question: str, context: QuestionSessionContext) -> str:
    if locale:
        return locale
    for text in [question, *(turn.question for turn in reversed(context.turns))]:
        if re.search(r"[一-鿿]", text):
            return "zh"
        if re.search(
            r"\b(?:what|why|how|which|hello|hi|thanks|thank|continue|go|please|is|the|score|severity|explain|can|compare|could)\b",
            text,
            re.I,
        ):
            return "en"
    return "zh"


def previous_subject_turn(context: QuestionSessionContext):
    return next(
        (turn for turn in reversed(context.turns) if dialogue_intent(turn.question) is None), None
    )


def conversational_reply(intent: str, language: str, context: QuestionSessionContext) -> str:
    english = language == "en"
    if intent == "conversation_acknowledgement":
        return "You're welcome." if english else "不客气。"
    if intent == "social_checkin":
        return "I'm here. What would you like to talk about?" if english else "我在。你想聊点什么？"  # noqa: RUF001
    if intent == "greeting":
        return ("Hi! What would you like to understand or investigate?" if english
                else "你好！你想了解哪个安全概念或事件？")  # noqa: RUF001
    if intent == "conversation_sources":
        return (
            "The previous answer has no cited web page to show."
            if english
            else "上一条回答没有列出可打开的网页出处。"
        )
    previous = previous_subject_turn(context)
    if previous:
        subject = previous.question.strip()[:70]
        return (
            f"For your earlier question “{subject}”, "
            "would you like an example or the supporting source?"
            if english
            else f"刚才你问到“{subject}”。你想让我举个例子，还是解释它的依据？"  # noqa: RUF001
        )
    return ("What would you like to know? You can ask about a security concept or a specific event."
            if english else "你想了解什么？可以问一个安全概念，也可以告诉我你关注的具体事件。")  # noqa: RUF001


def recalled_web_sources(decision, *, english: bool):
    sources = []
    seen = set()
    for citation in decision.citations:
        if not citation.evidence_ref.startswith("web-result:"):
            continue
        url, title = citation.locator.get("url"), citation.locator.get("title")
        if not isinstance(url, str) or not isinstance(title, str) or url in seen:
            continue
        parts = urlsplit(url)
        if (
            parts.scheme not in {"https", "http"}
            or not parts.hostname
            or parts.username
            or parts.password
        ):
            continue
        seen.add(url)
        sources.append(
            {"title": title[:240], "url": url[:1600], "evidence_ref": citation.evidence_ref}
        )
        if len(sources) == 4:
            break
    if not sources:
        return None
    text = ("The previous answer cited " if english else "上一条回答引用了这些网页。") + "\n".join(
        f"{item['title']}  {item['url']}" for item in sources
    )
    return text, {"decision_ref": decision.decision_id, "sources": sources}
