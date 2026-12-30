"""Reddit の人気スレを Arctic Shift から集め、claude -p で日本語のまとめ記事にする。

出力: data/articles/<日付>-<投稿ID>.json （1記事1ファイル。原文と訳文の両方を持つ）
ページとフィードは build.py が作る。
"""
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent
# GitHub Actions では公開リポジトリの data/ を記事置き場にする（MATOME_ARTICLES で指定）
ARTICLES = Path(os.environ.get("MATOME_ARTICLES") or ROOT / "data" / "articles")
API = "https://arctic-shift.photon-reddit.com/api"
UA = "kaigai-matome-feed/0.1 (personal reader)"

sys.stdout.reconfigure(encoding="utf-8")


def log(msg):
    print(datetime.now().strftime("%H:%M:%S"), msg, flush=True)


# ---------- Arctic Shift ----------

class Timeout(Exception):
    pass


def api_get(path, **params):
    """API を呼ぶ。混雑・タイムアウト（422/429）は待って2回まで再試行し、だめなら Timeout。"""
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                data = json.load(r)
            time.sleep(1.5)  # 無料サービスなので間を空ける
            return data
        except urllib.error.HTTPError as e:
            if e.code not in (422, 429):
                raise
            wait = int(e.headers.get("X-RateLimit-Reset") or 10)
            time.sleep(min(max(wait, 5), 60) + attempt * 5)
        except (urllib.error.URLError, TimeoutError):
            time.sleep(10)
    raise Timeout(path)


SUB_TIME_LIMIT = 180  # 1つの板にかける秒数の上限（AskReddit は15分以上かかったので外した）


def fetch_posts(sub, after, before, depth=0, started=None):
    """after〜before に立ったスレを全部取る。重い板は時間帯を半分に割って取り直す。"""
    started = started or time.time()
    fields = "id,title,score,num_comments,created_utc,over_18,subreddit,selftext,url,post_hint,author"
    posts, cur = [], before
    try:
        while True:
            d = api_get("/posts/search", subreddit=sub, after=after, before=cur,
                        limit=100, sort="desc", fields=fields)["data"]
            posts += d
            if time.time() - started > SUB_TIME_LIMIT:
                log(f"  r/{sub}: 時間切れ。取れた分だけ使う")
                return posts
            if len(d) < 100:
                return posts
            cur = int(min(p["created_utc"] for p in d))
    except Timeout:
        if depth >= 3 or time.time() - started > SUB_TIME_LIMIT:
            log(f"  r/{sub}: 混んでいて取れなかった部分を飛ばした")
            return posts
        mid = (after + cur) // 2
        return posts + fetch_posts(sub, mid, cur, depth + 1, started) + fetch_posts(sub, after, mid, depth + 1, started)


def fetch_thread(post, cfg):
    """スレの上位コメントと、その下の上位返信を取る。"""
    tree = api_get("/comments/tree", link_id=post["id"], limit=400,
                   start_breadth=40, start_depth=3)["data"]

    def usable(n):
        if n.get("kind") != "t1":
            return False
        c = n["data"]
        return (c.get("body") not in (None, "[deleted]", "[removed]")
                and c.get("author") != "AutoModerator" and not c.get("stickied"))

    def children(n):
        rep = n["data"].get("replies")
        if not isinstance(rep, dict):
            return []
        return [x for x in rep["data"]["children"] if usable(x)]

    def pack(c, op_author):
        return {"id": c["id"], "author": c["author"], "score": c["score"],
                "is_op": c["author"] == op_author, "body": c["body"][:10000]}
    # コメントは長さで切らない（10000 字は Reddit の上限）。前は 1200 字で切っていた。
    # 2026-12-05 にユーザーから「コメントの文字数制限は困る。件数が絞ってあるならそれでいい」と言われた。量は件数（config.json）で絞る

    tops = sorted([n for n in tree if usable(n)], key=lambda n: n["data"]["score"], reverse=True)
    fresh = bool(tops) and tops[0]["data"]["score"] <= 1
    if fresh:
        # 立ったばかりのスレは点数が全部 0〜1 で並びが当てにならない。返信の多い順にし、返信も点数で絞らない
        tops.sort(key=lambda n: len(children(n)), reverse=True)
    comments = []
    for n in tops[:cfg["comments_per_article"]]:
        item = pack(n["data"], post["author"])
        reps = sorted(children(n), key=lambda x: x["data"]["score"], reverse=True)
        item["replies"] = [pack(r["data"], post["author"]) for r in reps[:cfg["replies_per_comment"]]
                           if fresh or r["data"]["score"] >= 5]
        comments.append(item)
    return comments


# ---------- Claude ----------

NOTE_RULE = """- 解説: 英語の勉強に使う読者のための語句・イディオムの解説。読者は原文と訳と解説を並べて読み、英語の言い回しを覚えたい。
  解説は多めに付ける。目安は、短い書き込み1つにつき2〜5個、区切った部分（#1, #2 …）1つにつき1〜3個。
  1行に1つ「表現 … 意味（ひとこと説明）」の形で書く。表現は原文に出てくる形のまま書く。次のものを拾う:
  ・イディオム・熟語・句動詞（例: 「call it a day … 今日はここまでにする」「end up 〜ing … 結局〜することになる」）
  ・決まった言い回し・よく使う組み合わせ・自然な口語表現（例: 「I'm not gonna lie … 正直に言うと（gonna = going to）」）
  ・スラング・ネット略語・面白い言い回し（例: 「It's giving ... … 〜っぽい雰囲気（Z世代のスラング）」）
  ・ジョーク・ダジャレ・皮肉・ネットミーム・引用元（例: 「This is the way … ドラマ『マンダロリアン』の決めゼリフ。「それが道だ」と同意するときに使う」）
  ・日本人が知らないと話が分からない人名・作品名・地名・制度・略語
  ・中級者が意味を取り違えやすい単語（その文での意味を書く）
  訳文を読んでも「何を言っているのか」「何が面白いのか」が分からない所には、必ず解説を付ける。
  ジョークは、元の言い回しと、何がオチなのかを1〜2文で説明する。
  中学英語で分かる基本の単語（big, happy, go など）だけは取り上げない。
"""

PROMPT = """あなたは、日本の「海外の反応」系まとめブログの管理人です。
下の JSON は英語圏の Reddit のスレ（スレ主の投稿と上位コメント）です。日本人がサクサク楽しく読める記事用に翻訳してください。
「海外の人たちがこう盛り上がっている」というノリが伝わるのが大事。お堅い翻訳記事にはしない。

ルール:
- タイトル: 元の英語タイトルを素直に日本語に訳す。これが基本。
  訳が硬すぎて読む気にならなくなりそうなときだけ、意味を変えずに少し言い換えてよい（例:「〜が撮影される」「〜と判明」「〜を発表」のような新聞調は、普通の話し言葉に寄せる）。
  元のタイトルに無い意味や感情（「モテる」「感動」「炎上」「驚き」など）を足さない。煽り文句は付けない。前に「海外」も付けない。
  末尾に「　「コメントから選んだひと言」」を付けてよいのは、次の2つを両方満たすときだけ。ほとんどの記事には付けない（付けるのは多くても3本に1本）。
  ・タイトルだけで何の話か十分に分かる（ひと言が無くても内容が想像できる）
  ・ひと言が短くて、読んですぐ意味が分かり、笑える・共感できるなど読む気が増す（吹き替え調。例:「彼は天才だよ」「これは反則だろ」）
  内輪ネタ・説明が要る言い回し・タイトルを分かりにくくするひと言は付けない。迷ったら付けない。
  「〜に驚きの声」「〜が話題に」「〜と反響」のような使い古された決まり文句は使わない。長すぎるときは意味を変えずに縮めてよい。タイトルだけで何の話か分かること。「TIL that」は付けない。
  例: 英「TIL that Daniel Stern (Marv from Home Alone) was the voice of adult Kevin Arnold on The Wonder Years」
      → 「『ホーム・アローン』のマーヴ役は、『ワンダー・イヤーズ』で大人のケビンの声もやっていた」
      英「A pizza shop was listed on DoorDash without permission, so it used that to its advantage」
      → 「勝手にDoorDashに載せられたピザ屋、それを逆手にとって利用した」
  【悲報】【朗報】のような括弧の煽りや「www」は使わない。釣りすぎず、内容と合っていること。
  実際の事件・犯罪・死亡や悲劇の話は、茶化したり「〜しちゃった」のような軽い言い方にしない。加害者を英雄視・美化する言い方もしない（コメントの訳は原文に忠実でよい）。
- 背景: 日本人が前提を知らないと分かりにくい場合だけ、1〜2文で（アメリカの制度、人名、ネットミームなど）。不要なら「なし」。
- タグ: ジャンルを1〜2個、読点区切り（例: ニュース, 雑学, 仕事, 恋愛, ゲーム, 映画, スポーツ, 政治, テック, 生活, 動物, 歴史, 笑い）。
- 本文: スレ主の本文の翻訳。本文が空なら「なし」。
- コメント: 各コメントの翻訳。海外の反応ブログ定番の「吹き替え調」にする。洋画の吹き替えや翻訳小説のような、少し芝居がかった親しげな口調。
  例: 「なぜ彼はそんなことをしたんだい？」「これは最高だよ！」「彼は天才さ」「冗談だろ？」「勘弁してくれよ」「信じられないね」
      「オーマイガー」「なんてこった」「僕は〜だと思うね」「君は〜かい？」「〜だぜ」「〜なのさ」「〜だわ」（女性っぽい書き手なら）
  一人称は「僕」「俺」「私」を書き手のキャラで使い分ける。he / she は「彼」「彼女」と訳してよい。
  「です・ます」調は使わない（原文が本当に丁寧な場合だけ例外）。長い文は短く区切って読みやすくする。
  「ワイ」「草」「〜ンゴ」「〜やで」などの 5ch 語や関西弁、「マジ卍」のような今どきの若者言葉は使わない。lol / lmao は「（笑）」程度で。
  意味は変えない。皮肉や言葉遊びは日本語で通じるように意訳してよい。URL はそのまま残す。
""" + NOTE_RULE + """
先に判定: 読者は、少しでも「いい話でしょ？」と押し付けてくる、無理やり感のあるほっこり話が嫌い。
次に当てはまるスレは、他は何も書かずに「=== 除外」の1行だけを出力する。
- 人間の「いい話」を見せるための投稿: お年寄りや家族の微笑ましいエピソード、善行・親切、記念日、手作り、再会、回復報告、感謝の話など
- 「泣ける」「尊い」「人類捨てたもんじゃない」と感動させにきている投稿や、いいねを稼ぐための演出っぽい投稿
- コメントの大半が「素敵」「優しい」「泣ける」「おめでとう」「守りたい」などの称賛・祝福
コメントに軽い冗談が混じっていても、話そのものが上のタイプなら除外する。
ただし、動物や赤ちゃんの写真・動画（見たまま可愛い、面白い）は除外しない。
実際の事件・犯罪・事故・死亡・未解決事件の話は、どんな内容でも「いい話」ではないので絶対に除外しない。
別の理由で除外するもの: 投稿者本人の心の病・幻聴・妄想・自傷・自殺念慮など、いま助けを求めている個人的な危機の相談（他人の危機を読み物にしないため）。
残すのは、動物・赤ちゃん、意外な事実、ニュース、議論や意見の対立、ツッコミどころ、変な出来事、驚き、怒り、考えさせられる話。

除外しない場合は、次の形のテキストだけを出力してください（前後に説明を付けない。コメントは JSON にある id すべてについて書く）:
=== タイトル
（見出し）
=== 背景
（背景 または なし）
=== タグ
（タグ）
=== 本文
（本文の訳 または なし）
=== n:title
（スレのタイトルと本文の英語の解説。無ければこの見出しごと省く）
=== c:<コメントid>
（そのコメントの訳）
=== n:<コメントid>
（そのコメントの英語の解説。無ければこの見出しごと省く）
=== c:<次のコメントid>
（訳）

長い書き込みの区切り方: JSON で text の代わりに parts（長い書き込みを1〜2文ずつ区切った原文の配列）が付いているものは、
まとめて1つに訳さず、部分ごとに見出しを分けて訳し、その部分の解説をすぐ後に付ける（読者は 訳 → 原文 → 解説 の順に部分ごとに読む）。
部分の数と順番は parts と同じにする。1つも飛ばさず、最後の部分まで必ず訳す。途中で要約したり省略したりしない。
  例: parts が3つのコメント → === c:<id>#1 / === n:<id>#1 / === c:<id>#2 / === n:<id>#2 / === c:<id>#3 / === n:<id>#3
  スレ主の本文に body_parts があるとき → === 本文#1 / === n:本文#1 / === 本文#2 / === n:本文#2 …（=== 本文 は書かない）
  スレのタイトルの解説は === n:title に書く。
区切っていない書き込みの解説は、これまでどおり === n:<id> に1つにまとめる。

画像の文字: JSON に images があるときは、スレに付いている画像から読み取った文字（id は img1, img2 …）。
コメントと同じように === c:img1 / === n:img1 で訳と解説を書く（parts があれば === c:img1#1 / === n:img1#1 …）。
画像の文字も1つも飛ばさず訳す。スレの内容の中心なので、解説もコメントと同じくらい付ける。

スレ:
"""

NOTES_ONLY_PROMPT = """下の JSON は英語圏の Reddit のスレ（スレ主の投稿と上位コメント）です。
英語を勉強している日本人のために、解説だけを書いてください（翻訳は不要）。
""" + NOTE_RULE + """
次の形のテキストだけを出力してください（前後に説明を付けない。解説の無いものは見出しごと省く）:
=== n:title
（スレのタイトルと本文の解説）
=== n:<コメントid>
（そのコメントの解説）

スレ:
"""


def parse_sections(text):
    """「=== 見出し」で区切られた返答を辞書にする。JSON だと訳文中の " で壊れやすかったのでこの形にした。"""
    sec, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"^===\s*(.+?)\s*$", line)
        if m:
            cur = m.group(1)
            sec[cur] = []
        elif cur is not None:
            sec[cur].append(line)
    sec = {k: "\n".join(v).strip() for k, v in sec.items()}
    if "除外" in sec:
        return {"skip": True}
    none =lambda v: "" if v in ("なし", "（なし）") else v
    note_lines = lambda v: [x.strip().lstrip("-・* ").strip() for x in v.splitlines() if x.strip() and none(x.strip())]
    # 長い書き込みは「c:<id>#1」「本文#1」のように部分ごとに訳され、解説も「n:<id>#1」「n:本文#1」で部分ごとに来る
    parts, pnotes, notes = {}, {}, {}
    for k, v in sec.items():
        m = re.match(r"^(?:c:\s*(\S+?)|本文)\s*#\s*(\d+)$", k)
        if m:
            parts.setdefault(m.group(1) or "body", {})[int(m.group(2))] = none(v)
            continue
        m = re.match(r"^n:\s*(\S+?)\s*#\s*(\d+)$", k)
        if m:
            id_ = "body" if m.group(1) == "本文" else m.group(1)
            pnotes.setdefault(id_, {})[int(m.group(2))] = note_lines(v)
        elif k.startswith("n:"):
            notes[k[2:].strip()] = note_lines(v)
    joined = {id_: "\n\n".join(p[i] for i in sorted(p)) for id_, p in parts.items()}
    comments = {k[2:].strip(): v for k, v in sec.items() if k.startswith("c:") and "#" not in k}
    comments.update({k: v for k, v in joined.items() if k != "body"})
    return {"title": sec.get("タイトル", ""), "context": none(sec.get("背景", "")),
            "tags": [t.strip() for t in re.split(r"[、,，]", sec.get("タグ", "")) if t.strip()],
            "body": none(sec.get("本文", "")) or joined.get("body", ""),
            "comments": comments, "_parts": parts, "_pnotes": pnotes, "notes": notes}


OCR_PROMPT = """このフォルダにある画像ファイル {files} を、Read ツールで1枚ずつ開いて、写っている文字を読み取ってください。
- 文字は書き換えず、見えるとおりにそのまま書き写す（翻訳・要約・説明はしない）。改行・段落も画像に合わせる。
- 吹き出しやコマが複数ある画像は、読む順に上から書く。発言者の名前が画像に書いてあれば「名前: 発言」の形にする。
- ロゴ・透かし・ユーザー名の小さな表示・UI のボタン（Like, Reply など）のような、内容と関係ない文字は省く。
- 意味のある文字が無い画像（写真だけ・絵だけ）は「なし」と書く。

次の形のテキストだけを出力してください（前後に説明を付けない）:
=== 1
（1枚目の文字 または なし）
=== 2
（2枚目の文字 または なし）
"""


def ocr_media(thread, model):
    """スレの画像に写っている文字を読み取り、media の各画像に "ocr" として入れる（2026-12-10〜）。
    画像の中に文章がある投稿（本文が空で、画像だけのスレ）が多く、訳が無いと内容が分からないため。
    読み取った文字は、コメントと同じ仕組みで「訳 → 原文 → 解説」にする（all_texts / thread_src の img1, img2 …）。"""
    imgs = [m for m in thread.get("media") or [] if m["type"] == "image" and "ocr" not in m]
    if not imgs:
        return
    with tempfile.TemporaryDirectory() as tmp:
        names = []
        for i, m in enumerate(imgs, 1):
            ext = (re.search(r"\.(jpe?g|png|gif|webp)\b", m["url"], re.I) or [None, "jpg"])[1].lower()
            name = f"{i}.{ext}"
            try:
                req = urllib.request.Request(m["url"], headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=60) as r:
                    Path(tmp, name).write_bytes(r.read())
                names.append((i, name))
            except Exception as e:
                log(f"  画像 {i} を取れない（{type(e).__name__} {str(e)[:60]}）→ 文字は読まない")
        if not names:
            return
        prompt = OCR_PROMPT.replace("{files}", "、".join(n for _, n in names))
        r = subprocess.run(["claude", "-p", "--model", model, "--allowedTools", "Read", "--output-format", "text"],
                           input=prompt, capture_output=True, text=True, encoding="utf-8",
                           cwd=tmp, timeout=1200, shell=sys.platform == "win32")
    if r.returncode != 0:
        log(f"  画像の文字を読めなかった: {(r.stderr or r.stdout)[:200]}")
        return
    sec, cur = {}, None
    for line in r.stdout.splitlines():
        mm = re.match(r"^===\s*(\d+)\s*$", line)
        if mm:
            cur = int(mm.group(1))
            sec[cur] = []
        elif cur is not None:
            sec[cur].append(line)
    for i, _ in names:
        text = "\n".join(sec.get(i, [])).strip()
        imgs[i - 1]["ocr"] = "" if text in ("", "なし", "（なし）") else text
    log(f"  画像の文字を読み取った: {sum(1 for m in imgs if m.get('ocr'))} / {len(imgs)} 枚")


def image_texts(thread):
    """読み取った画像の文字を {"img1": 文字, …} にする。番号は media の中の画像の順（1から）。"""
    out, n = {}, 0
    for m in thread.get("media") or []:
        if m["type"] == "image":
            n += 1
            if m.get("ocr"):
                out[f"img{n}"] = m["ocr"]
    return out


def ask_claude(thread, model, force=False):
    """返答の形が崩れていたら、もう1回だけ頼む。"""
    ocr_media(thread, model)
    try:
        return _ask_claude(thread, model, force)
    except (ValueError, RuntimeError) as e:
        log(f"  やり直し（{str(e)[:60]}）")
        return _ask_claude(thread, model, force)


SPLIT_OVER = 250  # これより長い書き込みは、1〜2文ずつに区切って「訳 → 原文 → 解説」を交互に並べる
PART_SIZE = 260   # 1つの部分の目安の上限（文字数）。2文でもこれを超えるなら1文ずつ
PART_MIN = 60     # これより短い部分（「Lol.」など）は、次の文とまとめる
ABBR = re.compile(r"\b(?:Mr|Mrs|Ms|Dr|St|Jr|Sr|vs|etc|e\.g|i\.e|U\.S|approx|No)\.$", re.I)


def sentences(para):
    """段落を文に分ける。改行（箇条書きなど）も区切りにする。Mr. や e.g. では切らない。"""
    out = []
    for line in [x.strip() for x in para.split("\n") if x.strip()]:
        sents, start = [], 0
        for m in re.finditer(r"[.!?…]+[\"'”’)\]]*(?=\s+[\"'“‘(\[*]?[A-Z0-9])", line):
            sents.append(line[start:m.end()].strip())
            start = m.end()
        sents.append(line[start:].strip())
        for s in filter(None, sents):
            if out and out[-1][1] == "same" and ABBR.search(out[-1][0]):
                out[-1] = (out[-1][0] + " " + s, "same")
            else:
                out.append((s, "same"))
        out[-1] = (out[-1][0], "line")  # 行の終わり
    return [(s, "\n" if kind == "line" else " ") for s, kind in out]


def split_parts(text):
    """長い原文を1〜2文ずつに区切る（段落はまたがない）。短ければ1つのまま返す。"""
    text = (text or "").strip()
    if len(text) <= SPLIT_OVER:
        return [text]
    parts = []
    for para in [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]:
        cur, n, sep_prev = "", 0, " "
        for s, sep in sentences(para):
            if cur and (len(cur) < PART_MIN or (n < 2 and len(cur) + len(s) <= PART_SIZE)):
                cur += sep_prev + s
                n += 1
            else:
                if cur:
                    parts.append(cur)
                cur, n = s, 1
            sep_prev = sep
        if cur:
            parts.append(cur)
    return parts


def thread_src(thread):
    def item(id_, text):
        parts = split_parts(text)
        d = {"id": id_, **({"parts": parts} if len(parts) > 1 else {"text": text})}
        return d

    body = split_parts(thread["selftext"])
    src = {"subreddit": thread["subreddit"], "title": thread["title"],
           **({"body_parts": body} if len(body) > 1 else {"body": thread["selftext"]}),
           "comments": [{**item(c["id"], c["body"]),
                         "replies": [item(r["id"], r["body"]) for r in c["replies"]]}
                        for c in thread["comments"]]}
    imgs = image_texts(thread)
    if imgs:
        src["images"] = [item(k, v) for k, v in imgs.items()]
    return json.dumps(src, ensure_ascii=False)


def all_texts(thread):
    texts = {"body": thread["selftext"], **image_texts(thread)}
    for c in thread["comments"]:
        texts[c["id"]] = c["body"]
        for r in c["replies"]:
            texts[r["id"]] = r["body"]
    return texts


def missing_items(ja, thread):
    """返答から抜けている部分を (見出し, 原文) の列で返す。長いと返答が途中で切れることがあるため。"""
    miss = []
    for id_, text in all_texts(thread).items():
        en = split_parts(text)
        if len(en) > 1:
            got = ja["_parts"].get(id_, {})
            key = "本文" if id_ == "body" else f"c:{id_}"
            miss += [(f"{key}#{i + 1}", e) for i, e in enumerate(en) if not got.get(i + 1)]
        elif id_ != "body" and not ja["comments"].get(id_):
            miss.append((f"c:{id_}", text))
    return miss


FILL_PROMPT = """前に頼んだ Reddit のスレの翻訳で、訳が抜けていた部分があります。下の JSON の各部分を、前と同じルールで訳してください。
""" + NOTE_RULE + """
- 訳は海外の反応ブログ定番の「吹き替え調」（例:「これは最高だよ！」「彼は天才さ」「冗談だろ？」）。です・ます調や 5ch 語は使わない。意味は変えない。
- スレのタイトル（参考）: {title}

次の形のテキストだけを出力してください（前後に説明を付けない）。JSON の key をそのまま見出しにし、訳のすぐ後にその部分の解説を書く:
=== <key>
（訳）
=== n:<key から "c:" を除いたもの>
（解説。無ければこの見出しごと省く）
  例: key が c:abc#3 → === c:abc#3 / === n:abc#3、key が 本文#2 → === 本文#2 / === n:本文#2、key が c:xyz → === c:xyz / === n:xyz

部分:
"""
FILL_BATCH = 30  # 1回の頼み直しで送る部分の数（多すぎると、また途中で切れる）


def attach_parts(ja, thread):
    """区切って訳した部分を、原文の部分・解説と組にして ja["parts"] に入れる。数が合わない書き込みは組にしない（まとめて表示）。"""
    raw = ja.pop("_parts", {})
    pnotes = ja.pop("_pnotes", {})
    texts = all_texts(thread)
    out = {}
    for id_, got in raw.items():
        en = split_parts(texts.get(id_, ""))
        tr = [got.get(i + 1, "") for i in range(len(en))]
        nt = pnotes.get(id_, {})
        if len(en) > 1 and len(got) == len(en) and all(tr):
            out[id_] = [{"en": e, "ja": t, "notes": nt.get(i + 1, [])} for i, (e, t) in enumerate(zip(en, tr))]
        else:
            log(f"  {id_}: 区切った訳の数が合わない（原文 {len(en)} / 訳 {len(got)}）→ まとめて表示")
            key = "title" if id_ == "body" else id_  # 部分ごとの解説は、書き込み全体の解説に回す
            ja["notes"].setdefault(key, []).extend(x for i in sorted(nt) for x in nt[i])
    ja["parts"] = out
    return ja


def run_claude(prompt, model):
    # C:\dev の CLAUDE.md（作業ルール）を読ませないよう、作業フォルダを一時フォルダにする
    with tempfile.TemporaryDirectory() as tmp:
        r = subprocess.run(["claude", "-p", "--model", model, "--output-format", "text"],
                           input=prompt, capture_output=True, text=True, encoding="utf-8",
                           cwd=tmp, timeout=1200, shell=sys.platform == "win32")
    if r.returncode != 0:
        raise RuntimeError(f"claude -p failed: {r.stderr[:300] or r.stdout[:300]}")
    return r.stdout


def _ask_claude(thread, model, force=False):
    prompt = PROMPT
    if force:  # 自分で選んだスレなので「いい話は除外」の判定は外す
        prompt = re.sub(r"先に判定:.*?(?=除外しない場合は、)", "", PROMPT, flags=re.S)
        prompt = prompt.replace("除外しない場合は、次の形", "次の形")
    raw = run_claude(prompt + thread_src(thread), model)
    ja = parse_sections(raw)
    if ja.get("skip"):
        return ja
    # 長い記事は返答が途中で切れて、後半が訳されないことがある。抜けた部分だけ頼み直して最後まで埋める
    for _ in range(6):
        miss = missing_items(ja, thread)
        if not miss or not ja["title"]:
            break
        # 途中で切れた返答は最後の見出しが書きかけのことがあるので、最後の見出しは捨てて頼み直しに含める
        cut = raw.rfind("\n===")
        if cut > 0:
            raw = raw[:cut]
            ja = parse_sections(raw)
            miss = missing_items(ja, thread)
        log(f"  訳が抜けている部分 {len(miss)} 個を頼み直す")
        batch = {k: v for k, v in miss[:FILL_BATCH]}
        raw += "\n" + run_claude(FILL_PROMPT.replace("{title}", thread["title"])
                                 + json.dumps(batch, ensure_ascii=False), model)
        ja = parse_sections(raw)
    attach_parts(ja, thread)
    if not ja["title"]:
        raise ValueError("返答の形が違う（タイトルが無い）")
    ids = {c["id"] for c in thread["comments"]} | {x["id"] for c in thread["comments"] for x in c["replies"]}
    missing = ids - set(ja["comments"])
    if len(missing) > len(ids) // 2:
        raise ValueError(f"訳が足りない（{len(missing)}/{len(ids)} 件抜け）")
    return ja


# ---------- 同じ話題の重複よけ ----------

STOP = set("the a an and or of to in on at for with from by is are was were be been this that these those it its "
           "my your his her their our after before over under about into than then just very what when who how why "
           "til today learned".split())


def words(title):
    return {w for w in re.findall(r"[a-z0-9]+", title.lower()) if len(w) > 2 and w not in STOP}


def same_topic(t1, t2):
    """英語タイトルの大事な単語が6割以上かぶっていたら同じ話題とみなす（同じ動画が別の板に投稿される対策）。"""
    a, b = words(t1), words(t2)
    if min(len(a), len(b)) < 4:
        return False
    return len(a & b) / min(len(a), len(b)) >= 0.6


# ---------- main ----------

def image_of(p):
    url = p.get("url") or ""
    if re.search(r"\.(jpe?g|png|gif|webp)$", url, re.I) or p.get("post_hint") == "image":
        return url
    return ""


def media_of(p):
    """スレに付いている画像・動画を、ページに埋め込める形の一覧にする（2026-12-05〜）。
    種類: image（画像。ギャラリーは複数）/ reddit_video（v.redd.it。音つきは HLS）/ embed（YouTube・Streamable）/ thumb（リンク先のサムネイル）
    閲覧注意（NSFW）のスレは出さない。グロテスクな写真をフィードに流さないため。"""
    if p.get("over_18"):
        return []
    un = lambda u: html.unescape(u or "")
    url = p.get("url") or ""
    pv = ((p.get("preview") or {}).get("images") or [{}])[0].get("source", {}).get("url")
    poster = un(pv)
    out = []
    # ギャラリー（複数画像）。並び順は gallery_data にある
    meta = p.get("media_metadata") or {}
    if p.get("is_gallery") and meta:
        order = [x["media_id"] for x in (p.get("gallery_data") or {}).get("items", [])] or list(meta)
        caps = {x["media_id"]: x.get("caption", "") for x in (p.get("gallery_data") or {}).get("items", [])}
        for mid in order:
            m = meta.get(mid) or {}
            s = m.get("s") or {}
            if m.get("e") == "AnimatedImage" and s.get("mp4"):
                out.append({"type": "gif", "mp4": un(s["mp4"]), "caption": caps.get(mid, "")})
            elif s.get("u") or s.get("gif"):
                # Reddit が書いている URL をそのまま使う（.jpeg を .jpg にすると 404 になる。2026-12-05 確認）
                ext = (m.get("m") or "image/jpeg").split("/")[-1]
                out.append({"type": "image", "url": un(s.get("u") or s.get("gif")) or f"https://i.redd.it/{mid}.{ext}",
                            "caption": caps.get(mid, "")})
        return out
    rv = ((p.get("secure_media") or p.get("media") or {}).get("reddit_video")
          or ((p.get("preview") or {}).get("reddit_video_preview")))
    vid = re.search(r"v\.redd\.it/(\w+)", url)
    if rv and vid:
        # 署名つきの hls_url は期限が切れることがあるので、署名なしの URL を使う（2026-12-05 に再生できることを確認）
        return [{"type": "reddit_video", "hls": f"https://v.redd.it/{vid.group(1)}/HLSPlaylist.m3u8",
                 "mp4": rv.get("fallback_url", ""), "poster": poster, "gif": bool(rv.get("is_gif")),
                 "w": rv.get("width"), "h": rv.get("height")}]
    yt = re.search(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/)|youtu\.be/)([\w-]{11})", url)
    if yt:
        t = re.search(r"[?&](?:t|start)=(\d+)", url)
        return [{"type": "embed", "src": f"https://www.youtube-nocookie.com/embed/{yt.group(1)}"
                 + (f"?start={t.group(1)}" if t else ""), "url": url,
                 "poster": poster or f"https://i.ytimg.com/vi/{yt.group(1)}/hqdefault.jpg",
                 "short": "/shorts/" in url}]
    st = re.search(r"streamable\.com/(?:e/|o/)?(\w+)", url)
    if st:
        return [{"type": "embed", "src": f"https://streamable.com/e/{st.group(1)}", "url": url, "poster": poster}]
    img = image_of(p)
    if img and "reddit.com/gallery" not in img:
        if re.search(r"\.gifv$", img, re.I):  # imgur の gifv は mp4 で流す
            return [{"type": "gif", "mp4": re.sub(r"\.gifv$", ".mp4", img, flags=re.I)}]
        return [{"type": "image", "url": img}]
    if poster and not re.search(r"reddit\.com|redd\.it", url):
        return [{"type": "thumb", "url": poster, "link": url}]
    return []


def refresh_media():
    """今ある記事の画像・動画を Arctic Shift から取り直す（Claude は使わない）。python matome.py --media"""
    files = {f.stem.split("-", 1)[1]: f for f in ARTICLES.glob("*.json")}
    ids = sorted(files)
    for i in range(0, len(ids), 50):
        for p in api_get("/posts/ids", ids=",".join(ids[i:i + 50]))["data"]:
            f = files.get(p["id"])
            if not f:
                continue
            a = json.loads(f.read_text(encoding="utf-8"))
            ocr = {m.get("url"): m["ocr"] for m in a.get("media") or [] if "ocr" in m}  # 読み取った画像の文字は残す
            a["media"] = [{**m, **({"ocr": ocr[m["url"]]} if m.get("url") in ocr else {})} for m in media_of(p)]
            f.write_text(json.dumps(a, ensure_ascii=False, indent=1), encoding="utf-8")
            log(f"  {p['id']}: {', '.join(m['type'] for m in a['media']) or 'なし'}")


def add_notes(cfg):
    """解説（英語の勉強用）が無い記事に、解説だけを後から付ける。python matome.py --notes"""
    for f in sorted(ARTICLES.glob("*.json")):
        a = json.loads(f.read_text(encoding="utf-8"))
        if "notes" in a["ja"]:
            continue
        try:
            a["ja"]["notes"] = parse_sections(run_claude(NOTES_ONLY_PROMPT + thread_src(a), cfg["claude_model"]))["notes"]
            f.write_text(json.dumps(a, ensure_ascii=False, indent=1), encoding="utf-8")
            log(f"  ✔ 解説 {sum(map(len, a['ja']['notes'].values()))} 個: {a['ja']['title'][:40]}")
        except Exception as e:
            log(f"  {a['id']}: 失敗 {e}")


def main():
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    if sys.argv[1:] == ["--media"]:  # 今ある記事の画像・動画を取り直す（Claude は使わない）
        refresh_media()
        return
    if sys.argv[1:] == ["--notes"]:
        add_notes(cfg)
        return
    if sys.argv[1:] == ["--retranslate"]:  # 訳し方を変えたとき、今ある記事を全部訳し直す
        retranslate_all(cfg)
        return
    if len(sys.argv) == 3 and sys.argv[1] == "--raindrop":  # 例: python matome.py --raindrop 1y6i5ip
        save_to_raindrop(sys.argv[2], cfg)
        return
    if len(sys.argv) > 1 and re.search(r"reddit\.com|redd\.it", sys.argv[1]):
        # 例: python matome.py https://www.reddit.com/r/xxx/comments/abc123/... （そのスレだけ作る）
        make_from_url(sys.argv[1], cfg)
        return
    if len(sys.argv) > 1 and sys.argv[1].strip():  # 例: python matome.py 3 （試しに3本だけ作る）
        cfg["articles_per_run"] = int(sys.argv[1])
    ARTICLES.mkdir(parents=True, exist_ok=True)
    done = {f.stem.split("-", 1)[1] for f in ARTICLES.glob("*.json")}

    now = int(time.time())
    after = now - cfg["window_start_hours_ago"] * 3600
    before = now - cfg["window_end_hours_ago"] * 3600

    candidates = []
    for sub in cfg["subreddits"]:
        try:
            posts = fetch_posts(sub, after, before)
        except Exception as e:  # 1つの板の失敗で全体を止めない
            log(f"r/{sub}: 取得失敗 {e}")
            continue
        ok = [p for p in posts if not p.get("over_18")
              and p["score"] >= cfg["min_score"] and p["id"] not in done]
        ok.sort(key=lambda p: p["score"], reverse=True)
        candidates += ok[:cfg["max_per_subreddit"]]
        log(f"r/{sub}: {len(posts)} スレ中 候補 {len(ok[:cfg['max_per_subreddit']])}")

    candidates.sort(key=lambda p: p["score"], reverse=True)

    # 好きなジャンルの板（小さい板）は専用の枠で拾う。全体の👍順だと大きい板に負けて入らないため。
    # 1日では伸びたスレが無いことが多いので、少し前まで遡る。
    it = cfg.get("interest", {})
    picks = []
    i_after = now - it.get("window_start_hours_ago", 108) * 3600
    for sub, threshold in it.get("subreddits", {}).items():
        try:
            posts = fetch_posts(sub, i_after, before)
        except Exception as e:
            log(f"r/{sub}: 取得失敗 {e}")
            continue
        nsfw_ok = sub in it.get("allow_nsfw", [])
        ok = [p for p in posts if (nsfw_ok or not p.get("over_18"))
              and p["score"] >= threshold and p["id"] not in done]
        if ok:
            best = max(ok, key=lambda p: p["score"])
            best["_ratio"] = best["score"] / threshold
            picks.append(best)
        log(f"r/{sub}（好きなジャンル）: {len(posts)} スレ中 基準以上 {len(ok)}")
    picks.sort(key=lambda p: p["_ratio"], reverse=True)  # 基準をどれだけ上回ったか順
    for p in picks:
        p["_interest"] = True
    candidates = picks + [p for p in candidates if p["id"] not in {x["id"] for x in picks}]
    interest_made = 0

    # 過去の記事・今回選んだものと同じ話題は飛ばす
    seen_titles = [json.loads(f.read_text(encoding="utf-8"))["title"] for f in ARTICLES.glob("*.json")]
    # ただのいい話として除外したスレ（翌日にまた判定して枠を使わないよう記録する）
    skipped_file = ARTICLES.parent / "skipped.json"
    skipped = set(json.loads(skipped_file.read_text(encoding="utf-8"))) if skipped_file.exists() else set()
    log(f"候補 {len(candidates)} 本から {cfg['articles_per_run']} 本作る")

    made = 0
    for p in candidates:
        if made >= cfg["articles_per_run"]:
            break
        if p["id"] in skipped:
            continue
        if p.get("_interest") and interest_made >= it.get("slots", 5):
            continue
        if any(same_topic(p["title"], t) for t in seen_titles):
            log(f"  同じ話題なので飛ばす: {p['title'][:60]}")
            continue
        seen_titles.append(p["title"])
        try:
            ja = make_article(p, cfg)
            if ja is None:
                continue
            if ja.get("skip"):
                log(f"  除外（ただのいい話・個人の危機の相談）: {p['title'][:60]}")
                skipped.add(p["id"])
                skipped_file.write_text(json.dumps(sorted(skipped)), encoding="utf-8")
                continue
            made += 1
            interest_made += bool(p.get("_interest"))
            log(f"  ✔ {ja.get('title', '')[:50]}")
        except Exception as e:
            log(f"  {p['id']}: 失敗 {e}")
    log(f"完了: {made} 本作成")


RETRANS_MARK = "2026-12-05"  # この印が付いた記事は訳し直し済み（途中で止まっても、次は続きから）


def retranslate_all(cfg):
    """今ある記事を全部訳し直す。python matome.py --retranslate
    - スレを Arctic Shift から取り直す（古い記事は本文 3000 字・コメント 1200 字で切れて保存されているため）
    - 記事の日付・ファイル名は元のまま（全部が「今日の新着」としてフィードの一番上に来ないように）
    - Claude の上限に当たったら止める。もう一度実行すれば、訳し直していない記事から続ける"""
    files = sorted(ARTICLES.glob("*.json"), reverse=True)  # 新しい記事（フィードに出ている）から
    todo = [f for f in files if json.loads(f.read_text(encoding="utf-8")).get("retranslated") != RETRANS_MARK]
    log(f"訳し直す記事: {len(todo)} / {len(files)} 本")
    for n, f in enumerate(todo, 1):
        old = json.loads(f.read_text(encoding="utf-8"))
        try:
            posts = api_get("/posts/ids", ids=old["id"])["data"]
            thread = build_thread(posts[0], cfg) if posts else None
            if not thread:
                thread = {k: v for k, v in old.items() if k not in ("ja", "published")}
                log(f"  {old['id']}: 取り直せないので保存してある原文で訳す")
            # 取り直したら本文やコメントが消されていた（削除済み）ときは、保存してある方を使う
            if not thread["selftext"] and old.get("selftext"):
                thread["selftext"] = old["selftext"]
            if not thread["comments"]:
                thread["comments"] = old["comments"]
            ja = ask_claude(thread, cfg["claude_model"], force=True)
            article = {**thread, "ja": ja, "published": old["published"], "retranslated": RETRANS_MARK}
            f.write_text(json.dumps(article, ensure_ascii=False, indent=1), encoding="utf-8")
            log(f"  ✔ {n}/{len(todo)} 解説 {sum(map(len, ja['notes'].values())) + sum(len(p['notes']) for v in ja['parts'].values() for p in v)} 個: {ja['title'][:40]}")
        except Exception as e:
            log(f"  {old['id']}: 失敗 {str(e)[:200]}")
            if re.search(r"usage limit|rate limit|limit reached|hit your .{0,12}limit|quota|resets? ", str(e), re.I):
                log("Claude の上限に当たったようなので止める。時間をおいてもう一度 --retranslate すれば続きから")
                return


def build_thread(p, cfg):
    """スレの投稿とコメントを、訳す前の記事の形にする。コメントが取れなければ None。"""
    thread = {"id": p["id"], "subreddit": p["subreddit"], "title": p["title"],
              # 本文は切らない（前は 3000 字で切っていて、長い記事の後半が訳されなかった）
              "selftext": (p.get("selftext") or "")[:40000], "author": p["author"],
              "score": p["score"], "num_comments": p["num_comments"],
              "created_utc": int(p["created_utc"]),
              # 閲覧注意のスレ（事件系）は画像を出さない。グロテスクな写真をフィードに流さないため
              "image": "" if p.get("over_18") else image_of(p), "over_18": bool(p.get("over_18")),
              "media": media_of(p),  # 埋め込む画像・動画（ギャラリー・動画・YouTube など）
              "video": "video" in (p.get("post_hint") or "") or "v.redd.it" in (p.get("url") or ""),
              "link": "" if image_of(p) or re.search(r"reddit\.com|redd\.it", p.get("url") or "") else p.get("url", ""),
              "permalink": f"https://www.reddit.com/r/{p['subreddit']}/comments/{p['id']}/"}
    if thread["selftext"] in ("[deleted]", "[removed]"):
        thread["selftext"] = ""
    # ブラウザで読んだスレはコメントも読み済み（reddit_page.fetch）。Arctic Shift のときだけ取りに行く
    thread["comments"] = p["_comments"] if "_comments" in p else fetch_thread(p, cfg)
    return thread


def make_article(p, cfg, force=False):
    """スレ1本を訳して data/articles/ に保存する。force=True なら「いい話は除外」の判定をしない。
    コメントが取れなければ None、除外されたら {"skip": True}、作れたら訳（ja）を返す。"""
    thread = build_thread(p, cfg)
    if not thread["comments"]:
        log(f"  {p['id']}: コメントが取れない")
        return None
    ja = ask_claude(thread, cfg["claude_model"], force)
    if ja.get("skip"):
        return ja
    article = {**thread, "ja": ja,
               "published": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    day = datetime.now().strftime("%Y%m%d")
    (ARTICLES / f"{day}-{p['id']}.json").write_text(
        json.dumps(article, ensure_ascii=False, indent=1), encoding="utf-8")
    return ja


# ---------- 共有された URL から1本だけ作る ----------

POST_URL = re.compile(r"reddit\.com/(?:r/[^/]+/)?comments/([a-z0-9]+)|redd\.it/([a-z0-9]+)", re.I)


def post_id_of(url):
    """Reddit のスレの URL から投稿 ID を取り出す。短縮リンク（/r/xxx/s/AbCd）はリダイレクト先を読む。"""
    m = POST_URL.search(url)
    if not m and re.search(r"reddit\.com/r/[^/]+/s/", url):
        # reddit.com はデータセンターからだと弾くことがあるので、ホスト名とアクセスの仕方を変えて順に試す
        hosts = ["www.reddit.com", "old.reddit.com", "api.reddit.com", "np.reddit.com"]
        for host in hosts:
            for ua in (UA, "Mozilla/5.0 (Android 14; Mobile) Chrome/126.0 Mobile Safari/537.36"):
                u = re.sub(r"//[^/]+/", f"//{host}/", url, count=1)
                req = urllib.request.Request(u, headers={"User-Agent": ua}, method="GET")
                try:
                    with urllib.request.urlopen(req, timeout=30) as r:
                        m = POST_URL.search(r.geturl())
                        log(f"  短縮リンク {host}: {r.status} → {r.geturl()[:80]}")
                except urllib.error.HTTPError as e:  # 403 でも Location に行き先が入っていることがある
                    # 行き先に進んだあとで 403 になった場合は、その URL（e.url）に ID が入っている
                    m = POST_URL.search(e.headers.get("Location") or "") or POST_URL.search(e.url or "")
                    log(f"  短縮リンク {host}: HTTP {e.code} Location={(e.headers.get('Location') or '-')[:80]}")
                except Exception as e:
                    log(f"  短縮リンク {host}: {type(e).__name__} {str(e)[:60]}")
                if m:
                    break
            if m:
                break
    if not m:
        raise ValueError(f"スレの URL として読めない: {url}")
    return (m.group(1) or m.group(2)).lower()


def article_images(a):
    """Raindrop のサムネイル（cover / media）に渡す画像 URL の一覧。閲覧注意のスレは出さない。"""
    if a.get("over_18"):
        return []
    urls = []
    for m in a.get("media") or []:
        t = m.get("type")
        u = (m.get("url") if t in ("image", "thumb")
             else m.get("poster") if t in ("reddit_video", "embed", "gif")
             else "") or ""
        if u.startswith("http") and u not in urls:
            urls.append(u)
    if not urls and (a.get("image") or "").startswith("http"):
        urls.append(a["image"])
    return urls


def save_to_raindrop(pid, cfg):
    """記事のページを Raindrop.io に保存する。RAINDROP_TOKEN（テストトークン）が無ければ何もしない。
    push 直後は GitHub Pages がまだ 404 で pleaseParse が失敗したりページスクショになるため、
    cover と media を直接渡して保存する。"""
    token = os.environ.get("RAINDROP_TOKEN")
    if not token:
        log("RAINDROP_TOKEN が無いので Raindrop には保存しない")
        return
    f = next(ARTICLES.glob(f"*-{pid}.json"), None)
    if not f:
        raise SystemExit(f"記事が見つからない: {pid}")
    a = json.loads(f.read_text(encoding="utf-8"))
    imgs = article_images(a)
    body = {"link": cfg["site_url"].rstrip("/") + f"/posts/{pid}.html",
            "title": a["ja"]["title"], "excerpt": f"r/{a['subreddit']}",
            "type": "article",
            "tags": ["海外まとめ"] + a["ja"].get("tags", [])}
    if imgs:
        body["cover"] = imgs[0]
        body["media"] = [{"link": u, "type": "image"} for u in imgs]
    req = urllib.request.Request("https://api.raindrop.io/rest/v1/raindrop",
                                 data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                                          "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        log(f"Raindrop に保存した: {json.load(r).get('result')} {body['link']}（画像 {len(imgs)} 件）")


def fetch_post(pid, cfg):
    """スレ1本を読む。まずこの PC のブラウザ（reddit_page.py）、だめなら Arctic Shift。
    2026-12-22 に Arctic Shift が止まったため、ブラウザを先にした（点数・コメントも新しい）。
    GitHub の上では Playwright が無い・Reddit に 403 で弾かれるので、Arctic Shift だけになる。"""
    try:
        import reddit_page
        p, comments = reddit_page.fetch(pid, cfg)
        p["_comments"] = comments
        log(f"  ブラウザで読んだ（コメント {len(comments)} 件・画像や動画 {len(media_of(p))} 件）")
        return p
    except ImportError:
        log("  Playwright が無いので Arctic Shift で読む")
    except Exception as e:
        log(f"  ブラウザで読めなかった（{type(e).__name__} {str(e)[:120]}）→ Arctic Shift で読む")
    posts = api_get("/posts/ids", ids=pid)["data"]
    if not posts:
        raise SystemExit(f"Arctic Shift にまだ無い（立って数分〜数時間はかかる）: {pid}")
    return posts[0]


def make_from_url(url, cfg):
    ARTICLES.mkdir(parents=True, exist_ok=True)
    pid = post_id_of(url.strip())
    if os.environ.get("GITHUB_OUTPUT"):  # 後の工程（Raindrop への保存）に ID を渡す
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as g:
            g.write(f"post_id={pid}\n")
    # 同じスレをもう一度共有したら訳し直す（アプリを直したあとに訳し直したいため）。
    # 古いファイルは新しい記事ができてから消す。Raindrop には二重に保存しない
    old = list(ARTICLES.glob(f"*-{pid}.json"))
    if old:
        log(f"もう記事になっているので訳し直す: {pid}")
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as g:
                g.write("rerun=true\n")
    p = fetch_post(pid, cfg)
    log(f"r/{p['subreddit']}: {p['title'][:60]}")
    ja = make_article(p, cfg, force=True)
    if ja is None:
        raise SystemExit("コメントがまだ取れない。少し待ってからもう一度")
    new = f"{datetime.now().strftime('%Y%m%d')}-{pid}.json"
    for f in old:
        if f.name != new:
            f.unlink()
    log(f"完了{'（訳し直し）' if old else ''}: {ja.get('title', '')[:50]}")


if __name__ == "__main__":
    main()
