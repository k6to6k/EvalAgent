"""Contextual Chinese name patterns for Presidio's local PERSON recognizer."""

import re

# Common surnames constrain field-based recognition. spaCy still handles free text
# and names outside this list.
_SURNAME = (
    r"(?:欧阳|司马|上官|诸葛|东方|皇甫|尉迟|公孙|慕容|司徒|夏侯|令狐|长孙|"
    r"[赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜戚谢邹喻"
    r"柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗方俞任袁柳唐罗薛伍余米贝姚邵汪祁毛戴宋"
    r"熊纪舒屈项祝董梁杜阮蓝闵席季贾路江颜郭梅林钟徐邱高夏蔡田樊胡霍虞万柯卢莫"
    r"房裘缪解应宗丁邓洪包左石崔龚程邢裴陆荣甄封储靳段富巫乌焦巴牧山谷车侯全"
    r"宁仇甘厉戎祖武符刘景詹龙叶白赖卓关文温雷黎贺孟谭廖易凌曾]"
    r")"
)
_HAN = r"[\u3400-\u4dbf\u4e00-\u9fff]"
_NON_NAME = (
    r"某某?|先生|女士|小姐|同学|老师|经理|同事|师傅|医生|律师|警官|工|总|董|哥|姐|姨|叔|主任"
)
_NAME = rf"(?!{_SURNAME}(?:{_NON_NAME})(?!{_HAN})){_SURNAME}(?:(?!某){_HAN}){{1,2}}"
_FIELD = r"(?:姓名|收件人|联系人|对接人|报修人|负责人|申请人|签收人)"
_FIELD_PREFIX = rf"{_FIELD}[ \t]*(?:为|是|叫|[:：])[ \t]*"
_FIELD_END = r"""(?=[ \t]*(?:$|[\n,;.!?。；，！？、)）】\]"”]))"""
_ASSIGNMENT = r"(?:由|请托|托付给|请让|请[ \t]*|转交给|交给)"
_DUTY = r"(?:签收|负责|办理|处理|跟进|接收|领取|确认|核对)"
# Tails include punctuation so a short prefix of an organization or masked name
# cannot match. Action patterns match before a complete verb phrase.
PATTERNS = {
    "name_in_field": (rf'(?<={_FIELD_PREFIX}["“]?)' rf"{_NAME}{_FIELD_END}"),
    "name_in_bold_field": (rf"(?<={_FIELD_PREFIX}\*\*){_NAME}(?=\*\*{_FIELD_END})"),
    "name_in_assignment": (rf"(?<={_ASSIGNMENT}[ \t]*)" rf"{_NAME}(?={_DUTY}{_FIELD_END})"),
}

# These are unambiguous placeholders or organizational values in contact fields.
_NON_PERSON_VALUES = frozenset(
    {
        "前台",
        "采购部",
        "财务",
        "值班人员",
        "项目组",
        "高新区",
        "白名单",
        "未填写",
        "匿名",
    }
)
_MASKED_NAME = r"(?:[*＊×Xx]{1,}|某某?)"


# Keep the same shape checks for spaCy and contextual matches. Masking is
# considered within the name or immediately after it, without crossing a separator.
_HONORIFIC = re.compile(rf"{_SURNAME}(?:{_NON_NAME})")
_MASKED = re.compile(rf"{_SURNAME}{_HAN}{{0,2}}{_MASKED_NAME}")
_MASK_TAIL = re.compile(r"[*＊×]+")
_FIELD_VALUE = re.compile(rf'{_FIELD_PREFIX}["“]?(?:前台|值班)?$')
_REGION = re.compile(r"(?:华[东南北中]|东北|西北|西南)区")


def is_unmasked_person(text: str, start: int, end: int) -> bool:
    value = text[start:end]
    mask_tail = _MASK_TAIL.match(text, end)
    bold = mask_tail is not None and mask_tail.group() == "**" and text[:start].endswith("**")
    if _MASKED.fullmatch(value) or (mask_tail and not bold):
        return False
    if value in _NON_PERSON_VALUES or _REGION.fullmatch(value):
        return False
    return not (_HONORIFIC.fullmatch(value) and _FIELD_VALUE.search(text, 0, start))
