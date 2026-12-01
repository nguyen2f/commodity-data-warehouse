"""Property test cho quy tắc ``SET`` của ``dwh_discovery.sql_guard``."""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from dwh_discovery import sql_guard as g

# Mô hình tham chiếu lấy trực tiếp từ design (component 3, quy tắc 6), không đọc từ guard,
# để test cũng kiểm tra hằng số ALLOWED_SET_PARAMS của guard.
SPEC_ALLOWED_PARAMS = frozenset(
    {"default_transaction_read_only", "statement_timeout", "lock_timeout", "application_name"}
)
READ_ONLY_PARAM = "default_transaction_read_only"

# Tham số cố ý không được phép (SET TRANSACTION, SET ROLE, SET search_path...).
TRICKY_PARAMS = (
    "transaction", "role", "search_path", "session_authorization", "authorization",
    "transaction_read_only", "default_transaction_isolation", "work_mem", "local",
    "session", "default_transaction_deferrable", "idle_in_transaction_session_timeout",
)


def _ascii_lower(text: str) -> str:
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in text)


@st.composite
def random_case(draw: st.DrawFn, word: str) -> str:
    flips = draw(st.lists(st.booleans(), min_size=len(word), max_size=len(word)))
    return "".join(c.upper() if f else c.lower() for c, f in zip(word, flips))


identifiers = st.from_regex(r"\A[a-z_][a-z0-9_]{0,20}\Z", fullmatch=True)

params = st.one_of(
    st.sampled_from(sorted(SPEC_ALLOWED_PARAMS)),
    st.sampled_from(TRICKY_PARAMS),
    identifiers,
).flatmap(random_case)

# Giá trị (kind, văn bản SQL). Word không thuộc FORBIDDEN_WORDS (bị quy tắc 4 chặn riêng).
value_words = st.one_of(
    st.sampled_from(["on", "off", "true", "false", "yes", "no", "default", "dwh"]),
    identifiers,
).filter(lambda w: w not in g.FORBIDDEN_WORDS).flatmap(random_case)

value_numbers = st.tuples(
    st.sampled_from(["", "-", "+"]),
    # [0-9] thay cho \d: \d khớp cả chữ số Unicode, mà PostgreSQL coi là ký tự identifier.
    st.from_regex(
        r"\A([0-9]{1,9}|[0-9]{1,6}\.[0-9]{1,6}|\.[0-9]{1,6}|[0-9]{1,4}e[0-9]{1,2})\Z",
        fullmatch=True,
    ),
).map(lambda t: t[0] + t[1])

string_contents = st.one_of(
    st.sampled_from(["on", "ON", "30s", "5000", "dwh_phase1_discovery", "off", "", "'", "a;b", "--x"]),
    st.text(alphabet=st.characters(blacklist_characters="\x00", blacklist_categories=("Cs",)), max_size=20),
)
value_strings = string_contents.map(lambda s: "'" + s.replace("'", "''") + "'")

values = st.one_of(
    value_words.map(lambda w: ("WORD", w)),
    value_numbers.map(lambda n: ("NUMBER", n)),
    value_strings.map(lambda s: ("STRING", s)),
)

modifiers = st.sampled_from(["", "session", "local"]).flatmap(random_case)
separators = st.one_of(st.just("="), random_case("to"))
gaps = st.sampled_from([" ", "  ", "\t", "\n", " /* c */ ", " -- c\n"])


def expected_allowed(modifier: str, param: str, value_kind: str, value_text: str) -> bool:
    if _ascii_lower(modifier) == "local":
        return False
    p = _ascii_lower(param)
    if p not in SPEC_ALLOWED_PARAMS:
        return False
    if p == READ_ONLY_PARAM:
        return value_kind == "WORD" and _ascii_lower(value_text) == "on"
    return True


# Feature: dwh-phase1-database-discovery, Property 5: Quy tắc SET giữ nguyên read-only
@settings(max_examples=300, deadline=None)
@given(
    set_kw=random_case("set"),
    modifier=modifiers,
    param=params,
    sep=separators,
    value=values,
    gap_list=st.lists(gaps, min_size=4, max_size=4),
    trailing=st.sampled_from(["", ";", " ;", ";\n-- end"]),
)
def test_set_rule_keeps_read_only(set_kw, modifier, param, sep, value, gap_list, trailing):
    """**Validates: Requirements 2.2, 3.1**"""
    value_kind, value_text = value
    parts = [set_kw]
    if modifier:
        parts += [gap_list[0], modifier]
    parts += [gap_list[1], param, gap_list[2], sep, gap_list[3], value_text, trailing]
    sql = "".join(parts)

    decision = g.check(sql)
    want = expected_allowed(modifier, param, value_kind, value_text)

    assert decision.allowed == want, (sql, decision.reason)
    if not want:
        assert decision.reason, sql
