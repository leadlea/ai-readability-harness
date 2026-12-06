#!/usr/bin/env python3
"""読みやすさ検査（読みやすさハーネス）。AI エージェントのフック兼 CLI ツール。

対応: Kiro CLI V3（~/.kiro/hooks/）と Claude Code（~/.claude/hooks/）。
状態ファイルと許可リストは、このスクリプトの1つ上の階層の readability/ に置く。
  例: ~/.kiro/hooks/readability.py なら ~/.kiro/readability/allow.txt

根拠:
  Clark, Martin & Mahowald (2026) "Why is AI-generated language so hard to
  understand?" arXiv:2610.29162（CC BY 4.0）。最先端の LLM は、人が読むときに
  負荷がかかる特徴を人の文章より多く使う。このスクリプトは、その特徴を
  日本語と英語の文から正規表現で拾う。日本語の閾値は文化審議会
  「公用文作成の考え方」（2022年1月7日建議）に合わせた。

位置づけ:
  候補を出すだけで、採否は文脈で決める。論文も、構文解析で候補を出してから
  分類器で採否を決める二段構えをとっている（Appendix B.1）。

使い方:
  python3 readability.py lint FILE [FILE ...]   ファイルを検査する
  python3 readability.py lint -                 標準入力を検査する
  オプション: -v で「低」も表示する。--json で JSON を出力する。

フックのモード:
  pretool : PreToolUse。書き込み系ツールの対象パスを記録する。何も出力しない。
  prompt  : UserPromptSubmit。ターンの記録を初期化し、短い注意を stdout に出す。
  stop    : Stop。このターンで書いた文書ファイルを検査する。強い指摘があれば、
            1回だけ {"decision":"block"} を返して推敲のターンを求める。

設計方針:
  - 依存ライブラリなし。Python 3.9 互換。
  - フック自身の不具合では止めない（fail-open）。Kiro の Stop では exit 1 が
    追加のターンを始めるため、例外はすべて捕まえて 0 を返す。
  - ログには件数と stdin のキー名だけを残す。本文・パス・ファイル名は残さない。
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path

# ---- 設定 -------------------------------------------------------------
SCRIPT = Path(__file__).resolve()
TOOL_DIR = SCRIPT.parent.parent                # ~/.kiro または ~/.claude
STATE_DIR = TOOL_DIR / "readability"
SESSION_DIR = STATE_DIR / "sessions"
LAST_SESSION = STATE_DIR / "last_session"
LOG_FILE = STATE_DIR / "readability.log"
ALLOW_FILE = STATE_DIR / "allow.txt"   # 1行1語句。正式名称などを指摘から外す
STATE_TTL_SEC = 6 * 3600               # ターン記録の有効期限
LOG_MAX_BYTES = 256 * 1024

PROSE_EXT = {".md", ".markdown", ".mdx", ".txt", ".html", ".htm", ".tex", ".rst"}
MAX_FILE_BYTES = 2_000_000
EXCLUDE_DIRS = [str(TOOL_DIR) + os.sep]   # ハーネス自体は悪い例を含むので外す
# 各プロジェクトの設定フォルダにある指示ファイルも、規則の例を含むので外す
EXCLUDE_PARTS = ("/node_modules/", "/.git/", "/.kiro/steering/", "/.kiro/hooks/",
                 "/.kiro/skills/", "/.kiro/agents/", "/.claude/")
OPT_OUT = re.compile(r"readability\s*:\s*off", re.I)

# Stop で推敲を求める基準（1ファイルごと）
GATE_HIGH = 1             # 「高」が1件以上
GATE_MEDIUM = 5           # または「中」が5件以上、かつ
GATE_MEDIUM_RATE = 0.15   # 「中」が10文あたり1.5件以上（長い文書で少数の指摘に反応しない）
MAX_REASON_ITEMS = 12

REMINDER = (
    "[readability] 書く前に読者を1人決める。物を主語にして人の動詞を使わない。"
    "名詞は3つまでつなぎ、4つ以上は「の」「を」「する」でほどく。"
    "1文の論点は1つにし、60字を目安に分ける。助詞・述語・主語・that を省かない。"
    "関係は記号ではなく言葉で書く。"
)

SEV_ORDER = {"high": 0, "medium": 1, "low": 2}
SEV_JA = {"high": "高", "medium": "中", "low": "低"}

# 規則名と直し方。キーは出力と Stop の理由文で使う。
LABEL = {
    "anim": "物が主語なのに人の動詞",
    "enable": "物が主語の「〜を可能にする」",
    "verb": "名詞の動詞転用",
    "colloc": "珍しい語の組み合わせ",
    "noun": "名詞の連続",
    "len": "文が長い",
    "chain": "節のつなぎが多い",
    "no": "「の」の連続",
    "insert": "長い挿入",
    "sym": "記号で関係を代用",
    "ellip": "述語の省略",
}
HINT = {
    "anim": "人を主語に戻すか、条件と結果で書く（〜すると〜になる）",
    "enable": "人の動作で書く（〜を使うと、〜ができる）",
    "verb": "元の動作を書く（資産化する → 別の担当者も使える手順書にして残す）",
    "colloc": "新聞や公的文書に出てくる普通の言い方に直す",
    "noun": "「の」「を」「する」でほどく。正式名称なら allow.txt に1行追加する",
    "len": "60字を目安に文を分ける（公用文作成の考え方 Ⅲ-3 ア）",
    "chain": "「〜て、〜し、〜ため、」と続けず、句点で切る",
    "no": "「の」を3つ以上続けず、動詞を使って言い換える",
    "insert": "括弧の補足を文の外に出すか、別の文にする",
    "sym": "× → ／ — を言葉に直す（と、から、の後に、または）",
    "ellip": "述語まで書く（〜を実装 → 〜を実装する／実装した）",
}

# ---- 文字種 -----------------------------------------------------------
KANJI = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff々〆ヶヵ"
KATA = "\u30a1-\u30fa\u30fc-\u30fe\uff66-\uff9f"   # ・(U+30FB) は区切りとして除く
HIRA = "\u3041-\u309f"
FW_ALPHA = "Ａ-Ｚａ-ｚ"
JA_CHAR = re.compile(f"[{KANJI}{KATA}{HIRA}]")
JA_JOIN = re.compile(f"[{KANJI}{KATA}{HIRA}\u3000-\u303f\uff01-\uff5e・]")   # 句読点を含む
PLACEHOLDER = "〇"   # インラインコード・URL・数式の代わり。名詞の連続を切る

# ---- 日本語の検出パターン ---------------------------------------------
# 1) 物が主語なのに人の動詞（論文: inanimate subject + animate verb）
JA_SUBJ = (
    r"(?:データ|数字|数値|結果|ログ|コード|関数|メソッド|クラス|モジュール|ライブラリ"
    r"|フレームワーク|API|システム|モデル|アルゴリズム|設計|仕組み|仕様|文書|資料"
    r"|本書|本稿|本研究|本論文|論文|グラフ|市場|テスト|エラー|例外|バグ|プログラム"
    r"|スクリプト|ツール|機能|画面|ファイル|設定|パイプライン|ワークフロー|プロセス"
    r"|戦略|計画|指標|特徴量|コンパイラ|ブラウザ|サーバー?|キャッシュ|ドキュメント"
    r"|docstring|AI|〇|これ|それ"
    r"|この(?:仕組み|設計|関数|コード|方法|手法|結果|データ|ツール|機能|ルール|仕様"
    r"|方針|アプローチ|問題|課題|非対称性|パターン))"
)
JA_ANIM_VERB = (
    r"(?:望(?:む|ん|ま)|約束(?:する|し|され)|嫌(?:う|が|わ|っ)|好(?:む|ん|ま)"
    r"|教えて(?:くれ|いる)|(?<![" + KANJI + r"])語(?:る|って|った|らない|りかけ)"
    r"|物語(?:る|って|った)|訴え(?:る|て|か)|囁|ささや|叫(?:ぶ|ん)"
    r"|飲み込(?:む|ん|ま)|呑み込|噛みつ|嚙みつ|噛み付|嘘をつ|裏切(?:る|っ|ら)"
    r"|忘れ(?:る|て|た)|覚えて(?:いる|い|お)|知って(?:いる|い|お)|誤解(?:する|し)"
    r"|期待(?:する|し)|迷(?:う|っ|わ)|悩(?:む|ん|ま)|喜(?:ぶ|ん|ば)|怒(?:る|っ|ら)"
    r"|見逃(?:す|し|さ)|気(?:づ|付)(?:く|い|か)|諦め|頑張|助けて(?:くれ)"
    r"|守って(?:くれ)|拒(?:む|ん|ま)|信じ(?:る|て)|嘆(?:く|い)|眠(?:る|って|った)"
    r"|息づ|てくれ(?:る|ます|た))"
)
RE_JA_ANIM = re.compile(
    JA_SUBJ + r"\s?(?:は|が|も)、?[^。！？\nがは、]{0,20}?" + JA_ANIM_VERB)
RE_JA_ENABLE = re.compile(r"を可能に(?:する|し|して|した)|を可能と(?:する|し|して|した)")

# 2) 名詞の動詞転用（論文: denominal verbs）
RE_JA_VERB = re.compile(
    r"(?<![ァ-ヺー])(?:アライン|フィックス|キャッチアップ|レバレッジ|エンパワー"
    r"|アクセラレート|ドライブ|アジャスト|オーケストレート|ディープダイブ|イネーブル"
    r"|エンゲージ|ハンドル|ワーク|リーチ|ペイ|サーブ)(?:する|します|して|した|させ|され"
    r"|しない|しま|でき)"
    r"|(?<![" + KANJI + r"])(?:資産|型|仕組み|武器|血肉|自分ごと|自分事)化")

# 3) 普段の文章に出ない語の組み合わせ（論文: low-frequency n-grams）。網羅ではない
RE_JA_COLLOC = re.compile("|".join([
    r"解像度(?:を|が)(?:上げ|上が|高め|高ま|下げ|粗)",
    r"手触り",
    r"輪郭(?:を|が)(?:描|浮かび|見え|与え|つか|帯び)",
    r"地図(?:を|が)(?:描|手に|広げ|塗り替)",
    r"静かに(?:効|変え|変わ|進|広が|浸透|積み|支え|蝕|削|食|語|底上げ|侵食|浸食)",
    r"確かな手応え",
    r"温度感",
    r"腹落ち",
    r"(?<![" + KANJI + r"])刺さ(?:る|らない|った|ります)",
    r"景色が(?:変わ|一変)",
    r"紡(?:ぐ|い|が|ぎ)",
    r"寄り添(?:う|い|っ|わ|え)",
    r"羅針盤|道しるべ|架け橋|青写真",
    r"地殻変動|化学反応(?:を|が)(?:起こ|生)",
    r"武器(?:に|と)(?:なる|する|して|なり)",
    r"新たな地平|地平を(?:開|切)",
    r"という名の",
    r"余白(?:を|が)(?:残|生|つく|作|持)",
    r"息づ(?:く|い)",
    r"照らし出|を照らす",
    r"予算を食|忍耐(?:予算|を削|が削)",
]))

# 4) 名詞の連続（論文: stacked nouns）。数字は連続を切る（日付などを数えない）
RE_JA_RUN = re.compile(f"[{KANJI}{KATA}{FW_ALPHA}A-Za-z・＝]+")
RE_JA_SEG = re.compile(f"[{KANJI}]+|[{KATA}]+|[{FW_ALPHA}A-Za-z]+")
RE_HAS_JA_NOUN = re.compile(f"[{KANJI}{KATA}]")
RE_KANJI_HEAD = re.compile(f"[{KANJI}]")
SUFFIX = set("化的性率者用型式別時後前中内外上下等系版製制法費量数度値感力点面側層群部"
             "課室局所書表案論学会員長屋店社品物料金代税権圏界網器機剤症病薬館院")
INNER_SUFFIX = set("化的性率量者費側層群系版製別式型用等")   # 語の途中でも接尾辞と見なす字
PREFIX = set("再非未不無超新旧全各本当同総副準被反脱")
RE_QUOTED = re.compile(r"「[^」]*」|『[^』]*』|“[^”]*”")
QUOTE_MASK = "□"   # 引用・用語の言及を、位置を保ったまま隠す

# 5) 係り受けを遠くする形（論文: long dependencies／公用文 Ⅲ-3 カ・キ）
RE_JA_CHAIN = re.compile(r"(?:て|で|し|り|ため|ので|ながら|つつ|けれど|けど|ず|おり)、")
_NO_X = (r"[^\sの、。「」『』（）()をがはにへとでもや]{0,6}[" + KANJI + KATA
         + r"A-Za-z0-9][^\sの、。「」『』（）()をがはにへとでもや]{0,6}")
RE_JA_NO = re.compile(r"(?:" + _NO_X + r"の){3,}" + _NO_X)
RE_PAREN = re.compile(r"[（(]([^（()）]{26,})[）)]")

# 6) 省ける語を省く（論文: reduced object relatives の日本語での対応物）
RE_SYM = re.compile(
    r"(?<![0-9０-９])×(?![0-9０-９])|→|⇒|⇔|←|⟶|—|―|─{2,}|\s--\s"
    r"|(?<=\S)／(?=\S)|(?<=[" + HIRA + KATA + KANJI + r"])/(?=[" + HIRA + KATA + KANJI + r"])")
RE_JA_ELLIP = re.compile(r"を[" + KANJI + KATA + r"A-Za-z0-9・]{1,12}$")   # 〜を検討、で終わる
RE_TRAIL = re.compile(r"(?:\s*[（(][^（()）]*[）)])+\s*$|[。．.!！?？\s]+$")

# ---- 英語の検出パターン -----------------------------------------------
EN_SUBJ = (
    r"(?:function|method|class|module|library|framework|code|docstring|test|tests"
    r"|policy|data|dataset|model|system|pattern|config|file|script|tool|error"
    r"|exception|bug|parser|compiler|result|results|paper|study|approach|design"
    r"|pipeline|feature|api|metric|asymmetry|rule|check|patch|fix|song|worksheet"
    r"|objection|chaos|guitar|it|this|〇)"
)
EN_VERB = (
    r"(?:wants?|wanted|hopes?|hoped|promises?|promised|knows?|knew|thinks?"
    r"|believes?|swallows?|swallowed|eats?|ate|eating|bites?|forgets?|forgot"
    r"|remembers?|likes?|hates?|asks?|asked|cares?|misunderstands?"
    r"|insists?|refuses?|complains?|loves?|fears?|wishes?|deserves?|dislikes?"
    r"|enjoys?|worries)"
)
EN_ADV = (r"(?:quietly|silently|really|actually|just|still|never|always|already"
          r"|doesn['’]t|does not|didn['’]t|won['’]t|will|would|can|cannot|can['’]t)")
RE_EN_ANIM = re.compile(
    r"\b" + EN_SUBJ + r"\s+(?:" + EN_ADV + r"\s+)*" + EN_VERB + r"\b", re.I)
RE_EN_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’\-]*")
RE_EN_TOKEN = re.compile(r"[A-Za-z][A-Za-z]*(?:-[A-Za-z]+)*|\S")
EN_STOP = set("""
a an the and or but nor so yet for of in on at by to from with without within into onto
over under about above below between among through during before after since until while
as than then that this these those there here which who whom whose what when where why how
i you he she it we they me him her us them my your his its our their
is are was were be been being am do does did done have has had can could will would shall
should may might must not no yes all any each every some many much more most less least few
several both either neither other another such same own very also just only even still
already again ever never always often sometimes usually really quite rather too enough
almost new old good bad high low big small large long short first last next early late real
true false full main key top best better worse use uses used make makes made get gets got
run runs ran see sees saw show shows shown need needs keep keeps set sets put puts take takes
took give gives gave go goes went come comes came say says said know knows knew think thinks
thought find finds found work works worked call calls called try tries tried add adds added
change changes changed check checks fix fixes fixed one two three four five six seven eight
nine ten fold per via vs etc e g i like unlike upon across along around behind beyond despite
except inside outside toward towards versus whether because although though unless if else
whereas plus offer provide include require allow help let mean seem become remain contain
return create build read write follow lead apply ensure support describe explain compare
measure estimate predict compute evaluate
""".split())
EN_ADJ_SUFFIX = ("ous", "ive", "ful", "less", "able", "ible", "al", "ic", "ish", "ary")
ABBR = re.compile(r"\b(?:e\.g|i\.e|etc|al|vs|cf|Fig|Figs|Eq|Eqs|No|Dr|Mr|Ms|Prof|approx"
                  r"|resp|Sec|Ch|Tab)\.$")


class Finding:
    __slots__ = ("line", "sev", "rule", "detail", "snippet")

    def __init__(self, line, sev, rule, detail, snippet):
        self.line, self.sev, self.rule = line, sev, rule
        self.detail, self.snippet = detail, snippet

    def as_dict(self):
        return {"line": self.line, "severity": self.sev, "rule": self.rule,
                "label": LABEL[self.rule], "detail": self.detail, "snippet": self.snippet}


class Block:
    """検査の単位。kind は para / bullet / heading。starts は (文字位置, 行番号) の列。"""
    __slots__ = ("kind", "text", "starts")

    def __init__(self, kind, text, starts):
        self.kind, self.text, self.starts = kind, text, starts

    def line_at(self, offset):
        line = self.starts[0][1]
        for off, ln in self.starts:
            if off > offset:
                break
            line = ln
        return line


def _join(parts, starts, text, line):
    """段落の行をつなぐ。日本語どうしは空白なし、それ以外は空白1つでつなぐ。"""
    if not text:
        return
    offset = sum(len(p) for p in parts)
    if parts and not (JA_JOIN.match(parts[-1][-1:]) and JA_JOIN.match(text[:1])):
        parts.append(" ")
        offset += 1
    starts.append((offset, line))
    parts.append(text)


# ---- Markdown / テキスト ----------------------------------------------
RE_FENCE = re.compile(r"^\s*(```|~~~)")
RE_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*)$")
RE_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(.*)$")
RE_SKIPLINE = re.compile(r"^\s*(?:\||>|([-*_=])(\s*\1){2,}\s*$)")
RE_COMMENT_1 = re.compile(r"<!--.*?-->")
RE_INLINE = [
    (re.compile(r"`[^`\n]+`"), PLACEHOLDER),
    (re.compile(r"!\[([^\]]*)\]\([^)]*\)"), r"\1"),
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),
    (re.compile(r"https?://[^\s)>\]」）]+"), PLACEHOLDER),
    (re.compile(r"\$[^$\n]+\$"), PLACEHOLDER),
    (re.compile(r"<[^>\n]+>"), ""),
    (re.compile(r"\*\*|__|~~"), ""),
]


def clean_inline(s):
    for rx, rep in RE_INLINE:
        s = rx.sub(rep, s)
    return s.strip()


def blocks_markdown(text):
    lines = text.split("\n")
    blocks, start = [], 0
    if lines and lines[0].strip() == "---":          # front matter を飛ばす
        for j in range(1, min(len(lines), 200)):
            if lines[j].strip() == "---":
                start = j + 1
                break
    in_fence = in_comment = False
    para = None

    def flush():
        nonlocal para
        if para and para[0]:
            blocks.append(Block("para", "".join(para[0]), para[1]))
        para = None

    for idx in range(start, len(lines)):
        raw, ln = lines[idx], idx + 1
        if in_fence:
            in_fence = not RE_FENCE.match(raw)
            continue
        if RE_FENCE.match(raw):
            flush()
            in_fence = True
            continue
        if in_comment:
            if "-->" in raw:
                in_comment = False
            continue
        raw = RE_COMMENT_1.sub("", raw)
        if "<!--" in raw:
            raw, in_comment = raw.split("<!--")[0], True
        if not raw.strip() or RE_SKIPLINE.match(raw):   # 空行・表・引用・罫線
            flush()
            continue
        m = RE_HEADING.match(raw) or RE_BULLET.match(raw)
        if m:
            flush()
            kind = "heading" if RE_HEADING.match(raw) else "bullet"
            blocks.append(Block(kind, clean_inline(m.group(1)), [(0, ln)]))
            continue
        if para is None:
            para = ([], [])
        _join(para[0], para[1], clean_inline(raw), ln)
    flush()
    return blocks


# ---- HTML -------------------------------------------------------------
class _HTMLBlocks(HTMLParser):
    SKIP = {"script", "style", "pre", "code", "svg", "math", "noscript", "template",
            "textarea", "kbd", "samp", "table", "blockquote", "head"}
    BLOCK = {"p", "div", "section", "article", "header", "footer", "main", "aside", "nav",
             "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "figcaption", "caption",
             "dd", "dt", "dl", "summary", "details", "label", "button", "option", "body"}
    VOID = {"br", "hr", "img", "meta", "link", "input", "source", "wbr", "area", "base",
            "col", "embed", "param", "track"}
    HEAD = {"h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks, self.stack, self.skip = [], [], 0
        self.parts, self.starts, self.kind = [], [], None

    def _ctx_kind(self):
        for tag, _ in reversed(self.stack):
            if tag in self.HEAD:
                return "heading"
            if tag == "li":
                return "bullet"
        return "para"

    def flush(self):
        if self.parts:
            self.blocks.append(Block(self.kind or "para", "".join(self.parts), self.starts))
        self.parts, self.starts, self.kind = [], [], None

    def handle_starttag(self, tag, attrs):
        if tag in self.VOID:
            if tag in ("br", "hr"):
                self.flush()
            return
        marks = " ".join((v or "") for k, v in attrs if k in ("class", "id"))
        skip = tag in self.SKIP or "mermaid" in marks
        if tag in self.BLOCK:
            self.flush()
        self.stack.append((tag, skip))
        self.skip += 1 if skip else 0

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):   # 閉じ忘れに強くする
            if self.stack[i][0] == tag:
                if tag in self.BLOCK:
                    self.flush()
                self.skip -= sum(1 for _, s in self.stack[i:] if s)
                del self.stack[i:]
                return

    def handle_data(self, data):
        d = re.sub(r"\s+", " ", data).strip()
        if self.skip or not d:
            return
        if not self.parts:
            self.kind = self._ctx_kind()
        _join(self.parts, self.starts, d, self.getpos()[0])


def blocks_html(text):
    p = _HTMLBlocks()
    try:
        p.feed(text)
        p.close()
    except Exception:   # 壊れた HTML でも、読めたところまでで検査する
        pass
    p.flush()
    return p.blocks


# ---- TeX --------------------------------------------------------------
RE_TEX_SKIP = re.compile(
    r"\\begin\{(?:equation|align|gather|multline|eqnarray|displaymath|math|verbatim"
    r"|lstlisting|minted|tikzpicture|tabular|tabularx|longtable|algorithmic|algorithm"
    r"|thebibliography|comment)\*?\}")
RE_TEX_HEAD = re.compile(r"\\(?:part|chapter|section|subsection|subsubsection|paragraph)"
                         r"\*?\s*(?:\[[^\]]*\])?\{(.*)\}")
RE_TEX_ITEM = re.compile(r"^\s*\\item(?:\[[^\]]*\])?\s*(.*)$")
RE_TEX_CLEAN = [
    (re.compile(r"\\(?:cite[tp]?|ref|eqref|autoref|cref|Cref|label|url|includegraphics"
                r"|input|include)\*?(?:\[[^\]]*\])*\{[^}]*\}"), ""),
    (re.compile(r"\\(?:begin|end)\{[^}]*\}(?:\[[^\]]*\])?(?:\{[^}]*\})?"), ""),
    (re.compile(r"\\href\{[^}]*\}\{([^}]*)\}"), r"\1"),
    (re.compile(r"\\(?:texttt|verb)\{[^}]*\}"), PLACEHOLDER),
    (re.compile(r"\$\$.*?\$\$|\$[^$]+\$|\\\(.*?\\\)"), PLACEHOLDER),
    (re.compile(r"---"), "—"),
    (re.compile(r"--"), "–"),
    (re.compile(r"``|''"), '"'),
    (re.compile(r"~"), " "),
    (re.compile(r"\\[a-zA-Z@]+\*?(?:\[[^\]]*\])?"), ""),
    (re.compile(r"[{}]"), ""),
]


def tex_clean(s):
    for rx, rep in RE_TEX_CLEAN:
        s = rx.sub(rep, s)
    return re.sub(r"\s+", " ", s).strip()


def blocks_tex(text):
    lines = text.split("\n")
    begin = next((i for i, l in enumerate(lines) if "\\begin{document}" in l), -1)
    blocks, para, skip_end, in_display = [], None, None, False

    def flush():
        nonlocal para
        if para and para[0]:
            blocks.append(Block("para", "".join(para[0]), para[1]))
        para = None

    for idx in range(begin + 1, len(lines)):           # プリアンブルは飛ばす
        ln, line = idx + 1, re.sub(r"(?<!\\)%.*$", "", lines[idx])
        if skip_end:
            skip_end = None if skip_end in line else skip_end
            continue
        m = RE_TEX_SKIP.search(line)
        if m:
            flush()
            end = m.group(0).replace("\\begin", "\\end")
            skip_end = None if end in line else end
            continue
        if in_display:
            in_display = "\\]" not in line
            continue
        if "\\[" in line and "\\]" not in line:
            flush()
            in_display = True
            continue
        if not line.strip():
            flush()
            continue
        m = RE_TEX_HEAD.search(line) or RE_TEX_ITEM.match(line)
        if m:
            flush()
            kind = "heading" if RE_TEX_HEAD.search(line) else "bullet"
            blocks.append(Block(kind, tex_clean(m.group(1)), [(0, ln)]))
            continue
        if para is None:
            para = ([], [])
        _join(para[0], para[1], tex_clean(line), ln)
    flush()
    return blocks


# ---- 文の分割と言語判定 -----------------------------------------------
CLOSERS = "」』）)”\"'"


def split_sentences(text):
    out, start, i, n = [], 0, 0, len(text)
    while i < n:
        c = text[i]
        if c in "。！？":
            j = i + 1
            while j < n and text[j] in CLOSERS:
                j += 1
            out.append((start, j))
            start = i = j
            continue
        if (c in ".!?" and i + 2 < n and text[i + 1] == " "
                and (text[i + 2].isupper() or text[i + 2] in "\"“([")
                and not (c == "." and ABBR.search(text[max(0, i - 6):i + 1]))):
            out.append((start, i + 1))
            start = i = i + 2
            continue
        i += 1
    out.append((start, n))
    return [(a, b) for a, b in out if text[a:b].strip()]


def lang_of(s):
    ja = len(JA_CHAR.findall(s))
    if ja >= 5:
        return "ja"
    if ja == 0 and len(re.findall(r"[A-Za-z]{2,}", s)) >= 3:
        return "en"
    return None


def ja_len(s):
    """日本語の文字数。ASCII の1語は2字として数える。"""
    return len(re.sub(r"\s", "", re.sub(r"[A-Za-z0-9_.\-+#/:]+", "ab", s)))


def snip(s, a=None, b=None, width=40):
    if a is None:
        t = s.strip()
        return t if len(t) <= width else t[:width] + "…"
    lo, hi = max(0, a - 10), min(len(s), b + 10)
    return ("…" if lo else "") + s[lo:hi].strip() + ("…" if hi < len(s) else "")


# ---- 日本語の検査 -----------------------------------------------------
def noun_units(run):
    """助詞なしでつながった名詞の数の推定値。「・」で並べた部分は別々に数える。"""
    best = 0
    for part in re.split("[・＝]", run):
        units = 0
        for seg in RE_JA_SEG.findall(part):
            if RE_KANJI_HEAD.match(seg):
                n = len(seg)
                n -= 1 if n >= 3 and seg[-1] in SUFFIX else 0
                n -= sum(1 for c in seg[2:-1] if c in INNER_SUFFIX)
                n -= 1 if n >= 3 and seg[0] in PREFIX else 0
                units += max(1, math.ceil(n / 2))   # 漢語は2字で1語と見なす
            else:
                units += 1
        best = max(best, units)
    return best


def _trim_tail(s):
    prev = None
    while prev != s:
        prev, s = s, RE_TRAIL.sub("", s)
    return s


def _noun_findings(body):
    out = []
    for m in RE_JA_RUN.finditer(RE_QUOTED.sub(PLACEHOLDER, body)):
        run = m.group(0)
        if RE_HAS_JA_NOUN.search(run):
            u = noun_units(run)
            if u >= 4:
                out.append(("high" if u >= 5 else "medium", "noun", f"{u}語", run))
    return out


def check_ja(s, kind, allow):
    """日本語1文ぶんの指摘を (重要度, 規則, 詳細, 抜粋) の列で返す。"""
    body = s
    for a in allow:
        body = body.replace(a, PLACEHOLDER)
    out = _noun_findings(body)
    if kind == "heading":            # 見出しは名詞句でよいので、名詞の連続だけ見る
        return out
    n = ja_len(body)
    if n > 60:
        sev = "high" if n > 120 else "medium" if n > 80 else "low"
        out.append((sev, "len", f"{n}字", snip(s)))
    # 「」『』の中は用語の言及とみなし、位置を保ったまま隠してから照合する
    masked = RE_QUOTED.sub(lambda q: QUOTE_MASK * len(q.group(0)), body)
    for rx, rule in ((RE_JA_ANIM, "anim"), (RE_JA_ENABLE, "enable"), (RE_JA_VERB, "verb"),
                     (RE_JA_COLLOC, "colloc")):
        for m in rx.finditer(masked):
            detail = "" if rule in ("anim", "enable") else m.group(0)
            out.append(("medium", rule, detail, snip(body, m.start(), m.end())))
    k = len(RE_JA_CHAIN.findall(body))
    if k >= 3:
        out.append(("medium", "chain", f"{k}箇所", snip(s)))
    m = RE_JA_NO.search(body)
    if m:
        out.append(("medium", "no", "", m.group(0)))
    for m in RE_PAREN.finditer(body):
        if len(_trim_tail(body)) - m.end() > 3:      # 文末の括弧は挿入と見なさない
            out.append(("medium", "insert", f"{len(m.group(1))}字",
                        snip(body, m.start(), m.end())))
    syms = sorted({x.strip() for x in RE_SYM.findall(body)})
    if syms:
        out.append(("medium", "sym", " ".join(syms), snip(s)))
    tail = _trim_tail(body)
    if RE_JA_ELLIP.search(tail):
        out.append(("medium", "ellip", "", snip(tail[-30:])))
    return out


# ---- 英語の検査 -------------------------------------------------------
def en_stack(s):
    """小文字の名詞らしい語が続く最長の長さと、その語句を返す。"""
    toks = RE_EN_TOKEN.findall(re.sub(r"['’]s\b", " ", s))
    units_of = []
    for k, t in enumerate(toks):
        units = 0
        if t[0].isalpha() and (t[0].islower() or k == 0):
            for part in t.lower().split("-"):
                if (part and part not in EN_STOP and not part.endswith(("ly", "ed", "ing"))
                        and not part.endswith(EN_ADJ_SUFFIX)):
                    units += 1
        units_of.append(units)
    # 語尾 -s の語の後ろに名詞が続くなら、三単現の動詞と見なして連続を切る
    for k, t in enumerate(toks[:-1]):
        low = t.lower()
        if (units_of[k] and units_of[k + 1] and low.endswith("s")
                and not low.endswith(("ss", "us", "is", "ics"))):
            units_of[k] = 0
    best, best_span, run, run_start = 0, (0, 0), 0, 0
    for k, units in enumerate(units_of):
        if units:
            run_start = k if run == 0 else run_start
            run += units
            if run > best:
                best, best_span = run, (run_start, k + 1)
        else:
            run = 0
    return best, " ".join(toks[best_span[0]:best_span[1]])


def check_en(s, kind):
    u, phrase = en_stack(s)
    out = [("high" if u >= 5 else "medium", "noun", f"{u} words", phrase)] if u >= 4 else []
    if kind == "heading":
        return out
    w = len(RE_EN_WORD.findall(s))
    if w > 25:
        sev = "high" if w > 45 else "medium" if w > 30 else "low"
        out.append((sev, "len", f"{w} words", snip(s)))
    for m in RE_EN_ANIM.finditer(s):
        out.append(("medium", "anim", "", snip(s, m.start(), m.end())))
    syms = sorted({x.strip() for x in RE_SYM.findall(s)})
    if syms:
        out.append(("medium", "sym", " ".join(syms), snip(s)))
    return out


# ---- 検査の本体 -------------------------------------------------------
class Result:
    def __init__(self):
        self.findings, self.ja_chars, self.en_words, self.sentences = [], 0, 0, 0

    def count(self, sev):
        return sum(1 for f in self.findings if f.sev == sev)


def load_allow():
    try:
        rows = ALLOW_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return sorted({r.strip() for r in rows if r.strip() and not r.startswith("#")},
                  key=len, reverse=True)


def blocks_for(text, ext):
    if ext in (".html", ".htm"):
        return blocks_html(text)
    if ext == ".tex":
        return blocks_tex(text)
    return blocks_markdown(text)


def lint_text(text, ext=".md", allow=None):
    allow = load_allow() if allow is None else allow
    res = Result()
    for b in blocks_for(text, ext):
        spans = [(0, len(b.text))] if b.kind == "heading" else split_sentences(b.text)
        for a, z in spans:
            seg = b.text[a:z]
            s = seg.strip()
            lang = lang_of(s)
            if not lang:
                continue
            res.sentences += 1
            if lang == "ja":
                res.ja_chars += ja_len(s)
                items = check_ja(s, b.kind, allow)
            else:
                res.en_words += len(RE_EN_WORD.findall(s))
                items = check_en(s, b.kind)
            line = b.line_at(a + len(seg) - len(seg.lstrip()))   # 先頭の空白を飛ばす
            res.findings.extend(Finding(line, *it) for it in items)
    res.findings.sort(key=lambda f: (f.line, SEV_ORDER[f.sev]))
    return res


def lint_path(path, force=False, allow=None):
    """ファイルを検査する。読めない・大きすぎる・検査対象外の印がある場合は None。"""
    p = Path(path)
    try:
        if p.stat().st_size > MAX_FILE_BYTES:
            return None
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not force and OPT_OUT.search("\n".join(text.split("\n")[:20])):
        return None
    return lint_text(text, p.suffix.lower(), allow)


def format_result(name, res, verbose=False):
    shown = [f for f in res.findings if verbose or f.sev != "low"]
    out = [f"== {name}（日本語 {res.ja_chars}字、英語 {res.en_words}語、{res.sentences}文）"]
    for f in shown:
        detail = f"({f.detail})" if f.detail else ""
        out.append(f"L{f.line} {SEV_JA[f.sev]} {LABEL[f.rule]}{detail}: {f.snippet}")
    rules = list(dict.fromkeys(f.rule for f in shown))
    if rules:
        out.append("直し方:")
        out.extend(f"- {LABEL[r]}: {HINT[r]}" for r in rules)
    note = "" if verbose else "（低は -v で表示）"
    out.append(f"集計: 高 {res.count('high')}、中 {res.count('medium')}、"
               f"低 {res.count('low')}{note}")
    return "\n".join(out)


def mode_lint(args):
    verbose, as_json = "-v" in args, "--json" in args
    files = [a for a in args if a not in ("-v", "--json")]
    if not files:
        sys.stderr.write("使い方: readability.py lint [-v] [--json] FILE... | -\n")
        return 2
    allow, texts, data = load_allow(), [], []
    for f in files:
        if f == "-":
            name, res = "(stdin)", lint_text(sys.stdin.read(), ".md", allow)
        else:
            name, res = f, lint_path(f, force=True, allow=allow)
        if res is None:
            texts.append(f"== {name}: 読めないか、大きすぎるため検査しない")
            continue
        data.append({"file": name, "high": res.count("high"),
                     "medium": res.count("medium"), "low": res.count("low"),
                     "findings": [x.as_dict() for x in res.findings]})
        texts.append(format_result(name, res, verbose))
    print(json.dumps(data, ensure_ascii=False, indent=1) if as_json else "\n\n".join(texts))
    return 0


# ---- フック: 記録とログ -----------------------------------------------
# ターンの記録（sessions/*.json）には対象ファイルのパスを一時的に保存し、7日で消す。
PATH_KEY = re.compile(r"(path|file|target)", re.I)


def _log(event, detail=""):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            data = LOG_FILE.read_bytes()[-LOG_MAX_BYTES // 2:]
            LOG_FILE.write_bytes(data[data.find(b"\n") + 1:])
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')}\t{event}\t{detail}\n")
    except OSError:
        pass


def _read_stdin():
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        ev = json.loads(raw) if raw.strip() else {}
        return ev if isinstance(ev, dict) else {}
    except (ValueError, OSError):
        return {}


def _keys(ev):
    return "keys=" + ",".join(sorted(str(k) for k in ev))[:300]


def _safe(sid):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", sid)[:120] or "nosession"


def _sid(ev):
    """session_id が無い場合は、直近に使ったセッションを使う。"""
    sid = str(ev.get("session_id") or ev.get("sessionId") or "")
    if sid:
        return _safe(sid)
    try:
        if time.time() - LAST_SESSION.stat().st_mtime < STATE_TTL_SEC:
            return _safe(LAST_SESSION.read_text(encoding="utf-8").strip())
    except OSError:
        pass
    return "nosession"


def _fresh():
    return {"ts": time.time(), "files": {}, "revised": False}


def _load(sid):
    try:
        st = json.loads((SESSION_DIR / f"{sid}.json").read_text(encoding="utf-8"))
        if (time.time() - float(st.get("ts", 0)) < STATE_TTL_SEC
                and isinstance(st.get("files"), dict)):
            return st
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return _fresh()


def _save(sid, st):
    try:
        SESSION_DIR.mkdir(parents=True, exist_ok=True)
        (SESSION_DIR / f"{sid}.json").write_text(json.dumps(st, ensure_ascii=False),
                                                 encoding="utf-8")
        LAST_SESSION.write_text(sid, encoding="utf-8")
    except OSError:
        pass


def _prune():
    cutoff = time.time() - 7 * 86400
    try:
        for f in SESSION_DIR.glob("*.json"):
            if f.stat().st_mtime < cutoff:
                f.unlink()
    except OSError:
        pass


def _candidate_paths(obj, key="", out=None):
    """tool_input から、パスを表すキーの文字列だけを集める（本文は見ない）。"""
    out = [] if out is None else out
    if isinstance(obj, dict):
        for k, v in obj.items():
            _candidate_paths(v, str(k), out)
    elif isinstance(obj, list):
        for v in obj:
            _candidate_paths(v, key, out)
    elif isinstance(obj, str) and PATH_KEY.search(key) and "\n" not in obj and len(obj) < 1024:
        out.append(obj.strip())
    return out


def _is_target(p):
    if os.path.splitext(p)[1].lower() not in PROSE_EXT:
        return False
    if any(p.startswith(d) for d in EXCLUDE_DIRS):
        return False
    return not any(x in p for x in EXCLUDE_PARTS)


# ---- フック: モード ---------------------------------------------------
def mode_pretool():
    ev = _read_stdin()
    _log("pretool", _keys(ev))
    if "delete" in str(ev.get("tool_name") or "").lower():
        return 0
    cwd = str(ev.get("cwd") or os.getcwd())
    paths = []
    for raw in _candidate_paths(ev.get("tool_input") or {}):
        p = os.path.abspath(os.path.join(cwd, os.path.expanduser(raw)))
        if _is_target(p) and p not in paths:
            paths.append(p)
    if not paths:
        return 0
    sid = _sid(ev)
    st = _load(sid)
    for p in paths:
        if p not in st["files"]:
            try:
                st["files"][p] = os.path.getmtime(p)   # 書き込み前の更新時刻
            except OSError:
                st["files"][p] = None                  # 新しく作るファイル
    _save(sid, st)
    return 0   # PreToolUse の stdout は判定として読まれるので、何も出さない


def mode_prompt():
    ev = _read_stdin()
    _log("prompt", _keys(ev))
    _save(_sid(ev), _fresh())
    _prune()
    print(REMINDER)
    return 0


def _reason(failing):
    items = []
    for path, res in failing:
        for f in sorted(res.findings, key=lambda x: SEV_ORDER[x.sev]):
            if f.sev != "low":
                detail = f"({f.detail})" if f.detail else ""
                items.append(f"- {path} L{f.line} {SEV_JA[f.sev]} "
                             f"{LABEL[f.rule]}{detail}: {f.snippet}")
    more = len(items) - MAX_REASON_ITEMS
    lines = [
        "[readability] このターンで書いた文書に、読みやすさの指摘が残っています。",
        "検査の根拠: Clark et al. (2026) arXiv:2610.29162 の特徴と、公用文作成の考え方（2022）。",
        f"指摘（重要度の高い順、最大{MAX_REASON_ITEMS}件）:",
        *items[:MAX_REASON_ITEMS],
    ]
    if more > 0:
        lines.append(f"- ほか {more} 件（lint で全件を確認する）")
    lines += [
        "次の手順で1回だけ推敲してください。",
        "1. 各指摘の箇所を、読みやすさの規則（steering または CLAUDE.md）に従って書き直す。",
        "2. 正式名称・引用・コードなど直さない指摘は、そのままにして理由を1行で書く。",
        f"3. 直した後、python3 {SCRIPT} lint <ファイル> で確かめる。",
        "4. 直した件数と残した件数を、ユーザーに1行で報告する。",
        "この推敲の後は、次のユーザー入力まで再び止めません。",
    ]
    return "\n".join(lines)


def mode_stop():
    ev = _read_stdin()
    _log("stop", _keys(ev))
    sid = _sid(ev)
    st = _load(sid)
    # Claude Code は、Stop フックで続けたターンに stop_hook_active=true を付ける
    if st.get("revised") or ev.get("stop_hook_active") or not st["files"]:
        return 0
    allow, failing, checked = load_allow(), [], 0
    for path, before in st["files"].items():
        if not _is_target(path):
            continue                      # 記録した後に対象外になったパス
        try:
            now = os.path.getmtime(path)
        except OSError:
            continue                      # 書かれなかった、または消されたファイル
        if before is not None and now <= before:
            continue                      # このターンで変わっていない
        res = lint_path(path, allow=allow)
        if res is None:
            continue
        checked += 1
        medium = res.count("medium")
        if (res.count("high") >= GATE_HIGH or (medium >= GATE_MEDIUM
                                               and medium >= GATE_MEDIUM_RATE * res.sentences)):
            failing.append((path, res))
    if not failing:
        _log("stop-pass", f"checked={checked}")
        return 0
    st["revised"] = True
    _save(sid, st)
    sys.stdout.write(json.dumps({"decision": "block", "reason": _reason(failing)}))
    _log("stop-block", f"checked={checked}\tfailing={len(failing)}")
    return 0


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "lint":
        return mode_lint(sys.argv[2:])
    handler = {"pretool": mode_pretool, "prompt": mode_prompt, "stop": mode_stop}.get(mode)
    if handler is None:
        # 不明なモードでも 0 を返す。PreToolUse で 2 を返すとツールが止まるため。
        sys.stderr.write(__doc__ or "")
        return 0
    try:
        return handler()
    except Exception as e:  # フック自身の不具合では止めない（fail-open）
        _log("error", f"{mode}\t{type(e).__name__}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
