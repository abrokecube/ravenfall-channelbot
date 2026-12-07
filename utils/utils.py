from datetime import datetime, timedelta
import string
from typing import Iterable, Dict, List, Tuple

import thefuzz.process
import thefuzz

import ravenpy

import re 
from enum import Enum
from math import inf
import aiohttp

from bot.config import get_settings
from bot.clients.session import get_session
import logging

logger = logging.getLogger(__name__)



def strjoin(connecting_char: str, *strings: str, before_end: str | None=None, include_conn_char_before_end=False):
    str_list = [str(x) for x in strings if x]
    if len(str_list) > 1 and before_end is not None:
        if include_conn_char_before_end:
            str_list[-1] = f"{before_end}{str_list[-1]}"
        else:
            a = str_list.pop()
            str_list[-1] += f"{before_end}{a}"
    
    return connecting_char.join(str_list)

def strjoin_list(connecting_char: str, *strings: str, before_end: str | None=None, include_conn_char_before_end=False):
    str_list = [str(x) for x in strings if x]
    if len(str_list) > 1 and before_end is not None:
        if include_conn_char_before_end:
            str_list[-1] = f"{before_end}{str_list[-1]}"
        else:
            a = str_list.pop()
            str_list[-1] += f"{before_end}{a}"
    out_list = []
    for string in str_list:
        out_list.append(string)
        out_list.append(connecting_char)
    out_list.pop()
    return out_list

def strenclose(open_char: str, close_char: str, connecting_char: str, *strings: str):
    out = [open_char + str(x) + close_char for x in strings if x]
    if len(out) == 0:
        return None
    return connecting_char.join(out)

def strjoin_len(connecting_char: str, max_chars: int, *strings: str):
    result, current = [], ""

    for s in filter(None, strings):
        if current:
            candidate = current + connecting_char + s
        else:
            candidate = s
        
        if len(candidate) > max_chars:
            result.append(current)
            current = s
        else:
            current = candidate
    
    if current:
        result.append(current)
    
    return result

def strextend(base, max_chars: int, *strings: str):
    if isinstance(base, str):
        result, current = [], base
    elif isinstance(base, list):
        result, current = base[:-1], base[-1] if base else ""
    else:
        raise TypeError("Base must be a string or a list of strings")
    
    for s in filter(None, strings):
        if current:
            candidate = current + s
        else:
            candidate = s
        
        if len(candidate) > max_chars:
            result.append(current)
            current = s
        else:
            current = candidate
    
    if current:
        result.append(current)
    
    return result
def strprefix(prefix: str, string: str):
    if string:
        return f"{prefix}{string}"
    else:
        return ''
def rm_words(string: str, num: int):
    split = string.split(' ')
    if num > 0:
        return " ".join(split[num:])
    elif num < 0:
        return " ".join(split[:num])
    else:
        return string

def parse_time(iso_str: str):
    s = ""
    if iso_str[-1] == "Z":
        s = iso_str[:-1] + '+00:00'
    else:
        s = iso_str + '+00:00'
    return datetime.fromisoformat(s)

def pl(number: int | float, word: str, include_number=True):
    if word[-1].lower() == 's':
        word = word[:-1]
    if include_number:
        if number == 1:
            return f"{number:,} {word}"
        else:
            return f"{number:,} {word}s"
    else:
        if number == 1:
            return f"{word}"
        else:
            return f"{word}s"
def pl2(number: int | float, singular: str, plural: str, include_number=True):
    if include_number:
        if number == 1:
            return f"{number:,} {singular}"
        else:
            return f"{number:,} {plural}"
    else:
        if number == 1:
            return singular
        else:
            return plural
def unping(in_str: str):
    out = []
    for word in in_str.split():
        if len(word) < 3:
            out.append(word)
        elif len(word) < 6:
            out.append(f"\U000e0000{word}")
        else:
            a = word[:-2]
            b = word[-2:]
            out.append(f"\U000e0000{a}\U000e0000{b}")
    return ' '.join(out)

def truncate_sentence(in_string: str, char_limit: int):
    if len(in_string) <= char_limit:
        return in_string
    
    excess_chars = len(in_string) - char_limit
    str_split = in_string.split(" ")
    while excess_chars > 0 and len(str_split) > 0:
        excess_chars -= len(str_split.pop()) + 1
    
    if len(str_split) == 0:
        str_split.append(in_string[:char_limit])

    return " ".join(str_split).strip(string.punctuation) + "…"


class SplitWildcard:
    def __init__(self, min_words=0):
        self.min_words = min_words

class SplitFuzzyRatio(Enum):
    SIMPLE_RATIO = 1
    PARTIAL_RATIO = 2
    TOKEN_SORT_RATIO = 3
    TOKEN_SET_RATIO = 4
    PARTIAL_TOKEN_SORT_RATIO = 5
    PARTIAL_TOKEN_SET_RATIO = 6
    
_split_fuzzy_funcs = {
    SplitFuzzyRatio.SIMPLE_RATIO: thefuzz.process.fuzz.ratio,
    SplitFuzzyRatio.PARTIAL_RATIO: thefuzz.process.fuzz.partial_ratio,
    SplitFuzzyRatio.TOKEN_SORT_RATIO: thefuzz.process.fuzz.token_sort_ratio,
    SplitFuzzyRatio.TOKEN_SET_RATIO: thefuzz.process.fuzz.token_set_ratio,
    SplitFuzzyRatio.PARTIAL_TOKEN_SORT_RATIO: thefuzz.process.fuzz.partial_token_sort_ratio,
    SplitFuzzyRatio.PARTIAL_TOKEN_SET_RATIO: thefuzz.process.fuzz.partial_token_set_ratio,
}
    
class SplitQuery:
    def __init__(
            self, string_list: Iterable[str], min_match_thresh=90, 
            match_word_count=False, search_range=2, optional=False,
            return_result_count = 5, match_count = 1,
            match_algo: SplitFuzzyRatio = SplitFuzzyRatio.SIMPLE_RATIO
            ):
        self.string_list = string_list
        self.match_threshold = min_match_thresh
        self.match_word_count = match_word_count
        self.search_range = search_range
        self.optional = optional
        self.return_result_count = return_result_count
        self.max_match_count = match_count
        self.fuzzy_algo = match_algo
        self._grouped_by_word_count: Dict[int, List[str]] = {}
        self._max_word_count = 0
        self._min_word_count = inf
        for string in self.string_list:
            words = len(string.split())
            if not words in self._grouped_by_word_count:
                self._grouped_by_word_count[words] = []
            self._grouped_by_word_count[words].append(string)
            if words > self._max_word_count:
                self._max_word_count = words
            if words < self._min_word_count:
                self._min_word_count = words
        if self._min_word_count == 0:
            self.optional = True
        self._iterations = 0

class SplitResult:
    def __init__(self):
        self.text: str | None = None
        self.match_score: int = 0
        self.match_results: Iterable[Tuple[str, int]] = tuple()
        self.match_query = ""

def split_arguments(in_str: str | Iterable[str], *queries: SplitQuery | SplitWildcard
) -> Tuple[SplitResult | None]:
    if isinstance(in_str, str):
        in_args = in_str.split()
    else:
        in_args = in_str
    ptr_start = 0
    ptr_length = 1
    advance_pointer = False
    prev_is_wildcard = False
    out_results = [SplitResult() for _ in range(len(queries))]
    # print(f"split_arguments with {len(in_args)} queries")
    
    idx = -1    
    for query in queries:
        idx += 1
        advance_pointer = False
        if isinstance(query, SplitWildcard):
            prev_is_wildcard = True
            ptr_length = query.min_words
            advance_pointer = True
            if ptr_start+ptr_length > len(in_args):
                break
            out_results[idx].text = " ".join(in_args[ptr_start:ptr_start+ptr_length])
            
        elif isinstance(query, SplitQuery):
            query._iterations = 1
            if query.max_match_count <= 0:
                continue
            
            if len(query.string_list) == 0 and query.optional:
                out_results[idx].text = ''
                continue

            if ptr_start >= len(in_args):
                if query.optional:
                    out_results[idx].text = ''
                    ptr_length = 0
                else:
                    break
            while ptr_start < len(in_args):
                for x in range(query._max_word_count+query.search_range,0,-1):
                    if query.match_word_count and not x in query._grouped_by_word_count:
                        continue
                    ptr_length = x
                    if ptr_start+ptr_length > len(in_args):
                        continue
                    if query.match_word_count:
                        string_items = query._grouped_by_word_count[x]
                    else:
                        string_items = query.string_list
                    query_string = " ".join(in_args[ptr_start:ptr_start+ptr_length])
                    query_result = thefuzz.process.extract(
                        query_string, string_items, limit=query.return_result_count,
                        scorer=_split_fuzzy_funcs[query.fuzzy_algo]
                    )
                    # print(f"{idx}: {query_string}")
                    result, score = query_result[0]
                    if score > out_results[idx].match_score:
                        out_results[idx].match_score = score
                        out_results[idx].match_results = query_result
                        out_results[idx].match_query = query_string
                        # print(f"   Matched {result} ({score})")
                        if score > query.match_threshold:
                            advance_pointer = True
                            out_results[idx].text = result
                            if score == 100:
                                break
                if out_results[idx].text is None:
                    if query.optional:
                        out_results[idx].text = ''
                        ptr_length = 0
                        # break
                    if prev_is_wildcard:
                        if not out_results[idx-1].text:
                            out_results[idx-1].text = in_args[ptr_start]
                        else:
                            out_results[idx-1].text += f" {in_args[ptr_start]}"
                        ptr_start += 1
                    else:
                        break
                elif out_results[idx].text != '':
                    if query._iterations >= query.max_match_count:
                        break
                    else:
                        query._iterations += 1
                        out_results.append(SplitResult())
                        prev_is_wildcard = False
                        idx += 1
                        if advance_pointer:
                            ptr_start += ptr_length
                else:
                    break
            prev_is_wildcard = False
        else:
            raise ValueError("Argument must be SplitQuery or SplitWildcard")
        if advance_pointer:
            ptr_start += ptr_length
        ptr_length = 1
    if prev_is_wildcard:
        if ptr_start < len(in_args):
            out_results[-1].text = ' '.join(in_args[ptr_start:])
    return tuple(out_results)

tw_username_re = re.compile(r"^@?[a-zA-Z0-9][\w]{2,24}$")
def is_twitch_username(text: str):
    return bool(tw_username_re.match(text))


async def upload_to_bin(
    text: str,
    *,
    markdown: bool = False,
    title: str | None = None,
    wrap: str | None = None,
) -> str | None:
    """Upload text or markdown to the configured pastebin provider.

    Args:
        text: Content to upload.
        markdown: When True and using borkedbin, upload as rendered Markdown.
        title: Optional paste title (supported by borkedbin).
        wrap: Default line wrap for a borkedbin text paste: "off", "full" or
            "comfortable". The other pastebins ignore it.

    When the provider fails (no URL or an error), the text goes to rentry.co, and
    when rentry fails too, to pastes.dev, as raw text even for Markdown. Each
    pastebin is tried once.

    Returns:
        The URL of the uploaded paste, or None if every upload failed.
    """
    provider = get_settings().pastebin_provider
    uploaders = {
        "pastes": lambda: upload_to_pastes(text),
        "borkedbin": lambda: upload_to_borkedbin(text, markdown=markdown, title=title, wrap=wrap),
        "rentry": lambda: upload_to_rentry(text, markdown=markdown, title=title),
    }
    if provider not in uploaders:
        raise ValueError(f"Invalid pastebin provider: {provider}")
    order = [provider] + [p for p in ("rentry", "pastes") if p != provider]
    for name in order:
        try:
            url = await uploaders[name]()
        except Exception:
            logger.warning("Upload to %s failed", name, exc_info=True)
            continue
        if url:
            if name != provider:
                logger.info("Uploaded to %s after %s failed", name, provider)
            return url
        logger.warning("Upload to %s returned no URL", name)
    return None


RENTRY_URL = "https://rentry.co"


async def upload_to_rentry(
    text: str,
    *,
    markdown: bool = False,
    title: str | None = None,
) -> str | None:
    """Upload text or markdown to rentry.co, which always renders Markdown.

    Plain text goes in a code block so its lines stay as they are. Rentry has no
    title field, so a Markdown paste that doesn't start with a heading gets the
    title as one.

    Returns:
        The URL of the created paste, or None if rentry refused it.
    """
    if markdown:
        if title and not text.lstrip().startswith("#"):
            text = f"# {title}\n\n{text}"
    else:
        longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
        fence = "`" * max(3, longest + 1)
        text = f"{fence}\n{text}\n{fence}"
    session = get_session()
    # The session keeps no cookies, so the CSRF cookie is passed by hand.
    async with session.get(RENTRY_URL) as r:
        await r.read()
        cookie = r.cookies.get("csrftoken")
    if cookie is None:
        return None
    token = cookie.value
    async with session.post(
        f"{RENTRY_URL}/api/new",
        headers={"Referer": RENTRY_URL, "Cookie": f"csrftoken={token}"},
        data={"csrfmiddlewaretoken": token, "text": text},
    ) as r:
        if r.status != 200:
            await r.read()
            return None
        body = await r.json(content_type=None)
    if str(body.get("status")) != "200":
        logger.warning("Rentry refused the paste: %s", body.get("content"))
        return None
    return body.get("url")

async def upload_to_pastes(text: str):
    async with aiohttp.ClientSession() as s:
        r = await s.post(
            "https://api.pastes.dev/post",
            headers={
                "Content-Type": "text/plain"
            },
            data=text
        )
        if r.status == 201:
            return f"https://pastes.dev/{(await r.json())['key']}"
        else:
            return None

async def upload_to_borkedbin(
    text: str,
    *,
    markdown: bool = False,
    title: str | None = None,
    wrap: str | None = None,
) -> str | None:
    """Upload text or markdown to BorkedBin.

    Args:
        text: Content to upload.
        markdown: When True, post to `/api/add/markdown` instead of `/api/add/text`.
        title: Optional paste title (truncated to 80 characters).
        wrap: Default line wrap for viewers of a text paste ("off", "full" or
            "comfortable"), in place of their saved preference. Markdown pastes
            don't have it.

    Returns:
        The URL of the created paste, or None on non-200 response.
    """
    endpoint = "markdown" if markdown else "text"
    payload: dict[str, str] = {"content": text}
    if title:
        payload["title"] = title[:80]
    if wrap and not markdown:
        payload["wrap"] = wrap
    async with aiohttp.ClientSession() as s:
        r = await s.post(
            f"{get_settings().borkedbin_host}/api/add/{endpoint}",
            headers={
                "X-Api-Key": get_settings().borkedbin_api_key
            },
            json=payload
        )
        if r.status == 200:
            return (await r.json())['url']
        else:
            await r.text()  # Consume response to free connection
            return None

def get_char_identifier(char: ravenpy.Character):
    char_name = truncate_sentence(char.name, 40)
    if char_name == str(char.index):
        char_name = f"Character {char_name}"
    out_str = f"{char_name} ({char.character_index}, Lv{char.combat_level})"
    return out_str

def capitalize_first_letter(s: str):
    if not s:
        return s
    return s[0].upper() + s[1:]

def fill_whitespace(text: str, pattern: str = ". "):
    """
    Replace whitespace runs with a repeated pattern, keeping a single real space
    at each edge of the run. The total length of the run is preserved.

    Example:
        "a          b" -> "a . . . .  b"
    """
    def repl(m):
        run = m.group(0)
        run_len = len(run)
        if run_len <= 2:
            # Too short to fit pattern inside — leave as-is
            return run

        # Keep 1 space at each end
        inner_len = run_len - 2
        repeated = (pattern * ((inner_len // len(pattern)) + 1))[:inner_len]

        return " " + repeated + " "

    return re.sub(r' +', repl, text)
