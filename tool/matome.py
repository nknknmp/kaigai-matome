"""Reddit の人気スレを Arctic Shift から集め、claude -p で日本語のまとめ記事にする。

出力: data/articles/<日付>-<投稿ID>.json （1記事1ファイル。原文と訳文の両方を持つ）
ページとフィードは build.py が作る。
"""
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
                "is_op": c["author"] == op_author, "body": c["body"][:1200]}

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

NOTE_RULE = """- 解説: 英語の勉強に使う読者のためであり、日本語に訳しただけでは意味が通じない所を補うためのもの。1つの書き込みにつき0〜4個。
  1行に1つ「表現 … 意味（ひとこと説明）」の形で書く。次のものを拾う:
  ・スラング・熟語・ネット略語・面白い言い回し（例: 「It's giving ... … 〜っぽい雰囲気（Z世代のスラング）」）
  ・ジョーク・ダジャレ・皮肉・ネットミーム・引用元（例: 「This is the way … ドラマ『マンダロリアン』の決めゼリフ。「それが道だ」と同意するときに使う」）
  ・日本人が知らないと話が分からない人名・作品名・地名・制度・略語
  特に、訳文を読んでも「何を言っているのか」「何が面白いのか」が分からない書き込みには、必ず解説を付ける。解説なしで終わらせない。
  ジョークは、元の言い回しと、何がオチなのかを1〜2文で説明する。
  中学英語で分かる普通の単語や、訳文だけで十分に通じることは取り上げない。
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

長い書き込みの区切り方: JSON で text の代わりに parts（長い書き込みを区切った原文の配列）が付いているものは、まとめて1つに訳さず、
部分ごとに見出しを分けて訳す。部分の数と順番は parts と同じにする（原文の直後に訳を置いて読むため）。
  例: parts が3つのコメント → === c:<id>#1 / === c:<id>#2 / === c:<id>#3
  スレ主の本文に body_parts があるとき → === 本文#1 / === 本文#2 …（=== 本文 は書かない）
解説（=== n:<id>）は区切らず、書き込みごとに1つにまとめる。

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
    # 長い書き込みは「c:<id>#1」「本文#1」のように部分ごとに訳されてくる
    parts = {}
    for k, v in sec.items():
        m = re.match(r"^(?:c:\s*(\S+?)|本文)\s*#\s*(\d+)$", k)
        if m:
            parts.setdefault(m.group(1) or "body", {})[int(m.group(2))] = none(v)
    joined = {id_: "\n\n".join(p[i] for i in sorted(p)) for id_, p in parts.items()}
    comments = {k[2:].strip(): v for k, v in sec.items() if k.startswith("c:") and "#" not in k}
    comments.update({k: v for k, v in joined.items() if k != "body"})
    return {"title": sec.get("タイトル", ""), "context": none(sec.get("背景", "")),
            "tags": [t.strip() for t in re.split(r"[、,，]", sec.get("タグ", "")) if t.strip()],
            "body": none(sec.get("本文", "")) or joined.get("body", ""),
            "comments": comments, "_parts": parts,
            "notes": {k[2:].strip(): [x.strip().lstrip("-・* ").strip() for x in v.splitlines()
                                      if x.strip() and none(x.strip())]
                      for k, v in sec.items() if k.startswith("n:")}}


def ask_claude(thread, model, force=False):
    """返答の形が崩れていたら、もう1回だけ頼む。"""
    try:
        return _ask_claude(thread, model, force)
    except (ValueError, RuntimeError) as e:
        log(f"  やり直し（{str(e)[:60]}）")
        return _ask_claude(thread, model, force)


PART_SIZE = 350  # 長い書き込みを、だいたいこの文字数ごとに区切って訳す（原文と訳文を近くに並べるため）


def split_parts(text, size=PART_SIZE):
    """長い原文を段落（長すぎる段落は文）ごとに区切る。短ければ1つのまま返す。"""
    text = (text or "").strip()
    if len(text) <= size * 1.3:
        return [text]
    pieces = []  # (区切りの前に入れる文字, 文)
    for para in [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]:
        sents = [para] if len(para) <= size else re.split(r"(?<=[.!?])\s+", para)
        for i, s in enumerate(sents):
            pieces.append(("\n\n" if i == 0 else " ", s))
    parts = []
    for sep, s in pieces:
        if parts and len(parts[-1]) + len(s) <= size:
            parts[-1] += sep + s
        else:
            parts.append(s)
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
    return json.dumps(src, ensure_ascii=False)


def attach_parts(ja, thread):
    """区切って訳した部分を、原文の部分と組にして ja["parts"] に入れる。数が合わない書き込みは組にしない（まとめて表示）。"""
    raw = ja.pop("_parts", {})
    texts = {"body": thread["selftext"]}
    for c in thread["comments"]:
        texts[c["id"]] = c["body"]
        for r in c["replies"]:
            texts[r["id"]] = r["body"]
    out = {}
    for id_, got in raw.items():
        en = split_parts(texts.get(id_, ""))
        tr = [got.get(i + 1, "") for i in range(len(en))]
        if len(en) > 1 and len(got) == len(en) and all(tr):
            out[id_] = [{"en": e, "ja": t} for e, t in zip(en, tr)]
        else:
            log(f"  {id_}: 区切った訳の数が合わない（原文 {len(en)} / 訳 {len(got)}）→ まとめて表示")
    ja["parts"] = out
    return ja


def run_claude(prompt, model):
    # C:\dev の CLAUDE.md（作業ルール）を読ませないよう、作業フォルダを一時フォルダにする
    with tempfile.TemporaryDirectory() as tmp:
        r = subprocess.run(["claude", "-p", "--model", model, "--output-format", "text"],
                           input=prompt, capture_output=True, text=True, encoding="utf-8",
                           cwd=tmp, timeout=600, shell=sys.platform == "win32")
    if r.returncode != 0:
        raise RuntimeError(f"claude -p failed: {r.stderr[:300] or r.stdout[:300]}")
    return r.stdout


def _ask_claude(thread, model, force=False):
    prompt = PROMPT
    if force:  # 自分で選んだスレなので「いい話は除外」の判定は外す
        prompt = re.sub(r"先に判定:.*?(?=除外しない場合は、)", "", PROMPT, flags=re.S)
        prompt = prompt.replace("除外しない場合は、次の形", "次の形")
    ja = parse_sections(run_claude(prompt + thread_src(thread), model))
    if ja.get("skip"):
        return ja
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
    if sys.argv[1:] == ["--notes"]:
        add_notes(cfg)
        return
    if sys.argv[1:] == ["--retranslate"]:  # 訳し方を変えたとき、今ある記事を全部訳し直す
        for f in sorted(ARTICLES.glob("*.json")):
            a = json.loads(f.read_text(encoding="utf-8"))
            try:
                ja = ask_claude(a, cfg["claude_model"])
                if ja.get("skip"):
                    log(f"  ただのいい話と判定（今の訳のまま残す）: {a['ja']['title'][:50]}")
                    continue
                a["ja"] = ja
                f.write_text(json.dumps(a, ensure_ascii=False, indent=1), encoding="utf-8")
                log(f"  ✔ 解説 {sum(map(len, a['ja']['notes'].values()))} 個: {a['ja']['title'][:50]}")
            except Exception as e:
                log(f"  {a['id']}: 失敗 {e}")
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


def make_article(p, cfg, force=False):
    """スレ1本を訳して data/articles/ に保存する。force=True なら「いい話は除外」の判定をしない。
    コメントが取れなければ None、除外されたら {"skip": True}、作れたら訳（ja）を返す。"""
    thread = {"id": p["id"], "subreddit": p["subreddit"], "title": p["title"],
              "selftext": (p.get("selftext") or "")[:3000], "author": p["author"],
              "score": p["score"], "num_comments": p["num_comments"],
              "created_utc": int(p["created_utc"]),
              # 閲覧注意のスレ（事件系）は画像を出さない。グロテスクな写真をフィードに流さないため
              "image": "" if p.get("over_18") else image_of(p), "over_18": bool(p.get("over_18")),
              "video": "video" in (p.get("post_hint") or "") or "v.redd.it" in (p.get("url") or ""),
              "link": "" if image_of(p) or re.search(r"reddit\.com|redd\.it", p.get("url") or "") else p.get("url", ""),
              "permalink": f"https://www.reddit.com/r/{p['subreddit']}/comments/{p['id']}/"}
    if thread["selftext"] in ("[deleted]", "[removed]"):
        thread["selftext"] = ""
    thread["comments"] = fetch_thread(p, cfg)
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


def save_to_raindrop(pid, cfg):
    """記事のページを Raindrop.io に保存する。RAINDROP_TOKEN（テストトークン）が無ければ何もしない。"""
    token = os.environ.get("RAINDROP_TOKEN")
    if not token:
        log("RAINDROP_TOKEN が無いので Raindrop には保存しない")
        return
    f = next(ARTICLES.glob(f"*-{pid}.json"), None)
    if not f:
        raise SystemExit(f"記事が見つからない: {pid}")
    a = json.loads(f.read_text(encoding="utf-8"))
    body = {"link": cfg["site_url"].rstrip("/") + f"/posts/{pid}.html",
            "title": a["ja"]["title"], "excerpt": f"r/{a['subreddit']}",
            "tags": ["海外まとめ"] + a["ja"].get("tags", []), "pleaseParse": {}}
    req = urllib.request.Request("https://api.raindrop.io/rest/v1/raindrop",
                                 data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                                          "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        log(f"Raindrop に保存した: {json.load(r).get('result')} {body['link']}")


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
    posts = api_get("/posts/ids", ids=pid)["data"]
    if not posts:
        raise SystemExit(f"Arctic Shift にまだ無い（立って数分〜数時間はかかる）: {pid}")
    p = posts[0]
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
