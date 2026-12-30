"""data/articles/*.json から、ブログ風のページと Atom フィードを site/ に書き出す。"""
import html
import json
import os
import re
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parent
# GitHub Actions では公開リポジトリそのものが SITE、その data/ が記事置き場になる
ARTICLES = Path(os.environ.get("MATOME_ARTICLES") or ROOT / "data" / "articles")
SITE = Path(os.environ.get("MATOME_SITE") or ROOT / "site")
# 公開リポジトリの tool/ にコピーして GitHub Actions で動かすファイル（元はこのフォルダ）
TOOL_FILES = ["matome.py", "build.py", "config.json"]
JST = timezone(timedelta(hours=9))  # GitHub Actions は UTC で動くので、表示は日本時間に固定する

sys.stdout.reconfigure(encoding="utf-8")

CSS = """
:root{--bg:#f6f5f1;--card:#fff;--text:#222;--sub:#777;--line:#e2e0da;--accent:#c0392b;--name:#2e7d32;--quote:#f0eee8;--op:#1565c0}
@media (prefers-color-scheme:dark){:root{--bg:#17171a;--card:#202024;--text:#e6e6e6;--sub:#9a9a9a;--line:#33333a;--accent:#ff7a6b;--name:#7bc67e;--quote:#2a2a30;--op:#7ab4ff}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:"Hiragino Sans","Yu Gothic UI","Meiryo",sans-serif;line-height:1.75}
a{color:inherit}
header.site{background:var(--card);border-bottom:1px solid var(--line);padding:14px 16px}
header.site a{text-decoration:none;font-weight:700;font-size:1.25rem}
header.site p{margin:2px 0 0;color:var(--sub);font-size:.85rem}
main{max-width:760px;margin:0 auto;padding:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px 16px;margin-bottom:12px}
.card h2{font-size:1.05rem;margin:0 0 6px;line-height:1.5}
.card h2 a{text-decoration:none}
.card h2 a:hover{color:var(--accent)}
.meta{color:var(--sub);font-size:.8rem}
.tag{display:inline-block;border:1px solid var(--line);border-radius:99px;padding:0 8px;margin-right:4px;font-size:.75rem}
article h1{font-size:1.3rem;line-height:1.5;margin:4px 0 8px}
.context{background:var(--quote);border-radius:6px;padding:8px 12px;font-size:.9rem;margin:12px 0}
.res{margin:18px 0}
.res .head{font-size:.85rem;color:var(--sub)}
.res .head b{color:var(--name)}
.res .head .op{color:#fff;background:var(--op);font-weight:700;font-size:.7rem;border-radius:4px;padding:0 5px;margin-left:4px}
.res .body{margin:2px 0 0 1em;font-size:1rem}
.res.post{border-bottom:1px solid var(--line);padding-bottom:14px}
.res .en{margin:4px 0 0 1em;font-size:.85rem;color:var(--sub);font-family:system-ui,"Segoe UI",sans-serif;line-height:1.55;border-left:3px solid var(--line);padding-left:8px}
.res ul.notes{margin:6px 0 0 1em;padding:6px 10px 6px 1.6em;background:var(--quote);border-radius:6px;font-size:.85rem;line-height:1.6}
.res ul.notes li::marker{content:"📘 "}
.reply{margin-left:1.6em;border-left:2px solid var(--line);padding-left:10px}
img.post{max-width:100%;border-radius:6px;margin:8px 0}
figure.media{margin:10px 0}
.res.ocr{margin-top:0}
.res .imgtext{color:var(--sub);font-size:.85rem}
figure.media img.post,figure.media video.post{display:block;max-width:100%;max-height:80vh;margin:0 auto;border-radius:6px;background:#000}
figure.media img.post{background:none}
iframe.embed{display:block;width:100%;max-height:80vh;border:0;border-radius:6px;background:#000}
.cap{font-size:.8rem;color:var(--sub);margin-top:4px}
.res .cimg{margin:6px 0 0 1em}
.res .cimg img{max-width:100%;max-height:320px;border-radius:6px}
img.thumb{max-width:100%;max-height:240px;border-radius:6px;border:1px solid var(--line)}
.src{margin-top:24px;font-size:.85rem}
.srctop{margin:6px 0 10px;font-size:.9rem}
.res .en+.body,.res ul.notes+.body{margin-top:12px}
.pager{text-align:center;color:var(--sub);font-size:.85rem}
"""


def published_of(f):
    return json.loads(f.read_text(encoding="utf-8")).get("published", "")


def dedupe(folder):
    """同じスレのファイルが2つあれば（訳し直しで日付が変わったとき）、新しい方だけ残す。"""
    by_id = {}
    for f in folder.glob("*.json"):
        by_id.setdefault(f.stem.split("-", 1)[-1], []).append(f)
    for fs in by_id.values():
        fs.sort(key=published_of, reverse=True)
        for f in fs[1:]:
            f.unlink()


def load():
    dedupe(ARTICLES)
    arts = [json.loads(f.read_text(encoding="utf-8")) for f in ARTICLES.glob("*.json")]
    arts.sort(key=lambda a: a["published"], reverse=True)
    return arts


def text_html(s):
    """訳文をそのまま HTML に。改行と URL だけ生かす。"""
    s = html.escape(s or "")
    s = re.sub(r"(https?://[^\s<&]+)", r'<a href="\1" rel="noopener">\1</a>', s)
    return s.replace("\n", "<br>")


SPLIT_OVER = 450  # これより長い書き込みは、原文と訳を段落ごとに交互に並べる


def pairs_of(ja_text, en_text, parts=None, prefix=""):
    """1書き込みを (訳, 原文) の組の列にする。区切って訳した記事は parts を使う。
    古い記事は、訳と原文の段落の数が同じときだけ段落で組にする（合わなければ1組のまま）。"""
    # 組は (訳, 原文, その部分の解説)。2026-12-05 から部分ごとに解説が付く（古い記事は空）
    if parts:
        pairs = [(p["ja"], p["en"], p.get("notes") or []) for p in parts]
    else:
        pairs = [(ja_text, en_text, [])]
        if len(en_text or "") > SPLIT_OVER:
            jp = [p for p in re.split(r"\n\s*\n", ja_text or "") if p.strip()]
            ep = [p for p in re.split(r"\n\s*\n", en_text) if p.strip()]
            if len(jp) == len(ep) > 1:
                pairs = []
                for j, e in zip(jp, ep):  # 短い段落は前とまとめる
                    if pairs and len(pairs[-1][1]) + len(e) <= 350:
                        pairs[-1] = (pairs[-1][0] + "\n\n" + j, pairs[-1][1] + "\n\n" + e, [])
                    else:
                        pairs.append((j, e, []))
    if prefix:
        pairs[0] = (pairs[0][0], prefix + (("\n\n" + pairs[0][1]) if pairs[0][1] else ""), pairs[0][2])
    return pairs


COMMENT_IMG = re.compile(r"!\[gif\]\(giphy\|([\w-]+)[^)]*\)"
                         r"|(https?://(?:i\.redd\.it|i\.imgur\.com|preview\.redd\.it)/[^\s)\]]+?\.(?:jpe?g|png|gif|webp)(?:\?[^\s)\]]*)?)(?=[\s)\]]|$)",
                         re.I)


def comment_images(text, inline):
    """コメントに貼られた画像（Reddit の画像リンク・GIPHY の GIF）を、そのコメントの下に表示する。"""
    urls = []
    for m in COMMENT_IMG.finditer(text or ""):
        u = f"https://i.giphy.com/{m.group(1)}.webp" if m.group(1) else html.unescape(m.group(2))
        if u not in urls:
            urls.append(u)
    st = ' style="max-width:100%;max-height:320px"' if inline else ''
    return "".join(f'<div class="cimg"><a href="{html.escape(u)}" rel="noopener">'
                   f'<img src="{html.escape(u)}" alt="" loading="lazy"{st}></a></div>' for u in urls)


def media_html(a, inline, after_image=None):
    """スレの画像・動画を埋め込む。
    ページ: Reddit の動画は <video>（音つきの HLS をスクリプトで流す）、YouTube・Streamable は iframe。
    フィード（inline=True）: フィードリーダーは iframe やスクリプトを消すことが多いので、サムネイルに「▶ 再生」のリンクを付ける。"""
    e = html.escape
    h = []
    play_link = a["permalink"]
    n_img = 0
    for m in a.get("media") or []:
        t = m["type"]
        cap = f'<div class="cap">{e(m["caption"])}</div>' if m.get("caption") else ""
        if t == "image":
            h.append(f'<figure class="media"><a href="{e(m["url"])}" rel="noopener">'
                     f'<img class="post" src="{e(m["url"])}" alt="" loading="lazy"></a>{cap}</figure>')
            n_img += 1
            if after_image:  # 画像から読み取った文字の「訳 → 原文 → 解説」（2026-12-10〜）
                h.append(after_image(n_img))
        elif t == "gif":
            h.append(f'<figure class="media"><video class="post" src="{e(m["mp4"])}" autoplay muted loop playsinline controls></video>{cap}</figure>'
                     if not inline else f'<p>🎞 <a href="{e(play_link)}" rel="noopener">動く画像（元スレで見る）</a></p>')
        elif t == "reddit_video":
            if inline:
                thumb = f'<img src="{e(m["poster"])}" alt="" style="max-width:100%"><br>' if m.get("poster") else ""
                h.append(f'<p><a href="{e(play_link)}" rel="noopener">{thumb}▶ 動画を再生（元スレ）</a></p>')
            elif m.get("gif"):  # 音の無い短い動画（GIF 扱い）
                h.append(f'<figure class="media"><video class="post" src="{e(m["mp4"])}" autoplay muted loop playsinline controls></video></figure>')
            else:
                poster = f' poster="{e(m["poster"])}"' if m.get("poster") else ""
                h.append(f'<figure class="media"><video class="post" controls playsinline preload="none"{poster} '
                         f'src="{e(m["mp4"])}" data-hls="{e(m["hls"])}"></video></figure>')
        elif t == "embed":
            if inline:
                thumb = f'<img src="{e(m["poster"])}" alt="" style="max-width:100%"><br>' if m.get("poster") else ""
                h.append(f'<p><a href="{e(m["url"])}" rel="noopener">{thumb}▶ 動画を再生</a></p>')
            else:
                ratio = "9/16" if m.get("short") else "16/9"
                h.append(f'<figure class="media"><iframe class="embed" style="aspect-ratio:{ratio}" src="{e(m["src"])}" loading="lazy" '
                         'allow="autoplay; encrypted-media; picture-in-picture; fullscreen" allowfullscreen '
                         f'referrerpolicy="strict-origin-when-cross-origin"></iframe>'
                         f'<div class="cap"><a href="{e(m["url"])}" rel="noopener">元の動画を開く</a></div></figure>')
        elif t == "thumb":
            st = ' style="max-width:100%"' if inline else ''
            h.append(f'<p><a href="{e(m["link"])}" rel="noopener"><img class="thumb" src="{e(m["url"])}" alt="" loading="lazy"{st}></a></p>')
    return "\n".join(h)


# 音つきの Reddit 動画（HLS）を流すスクリプト。Safari などは <video> がそのまま HLS を再生できるので hls.js は使わない。
# どちらも無理なブラウザでは、src の mp4（音なし）がそのまま再生される
HLS_SCRIPT = """<script src="https://cdnjs.cloudflare.com/ajax/libs/hls.js/1.5.13/hls.min.js"></script>
<script>
document.querySelectorAll('video[data-hls]').forEach(function (v) {
  var src = v.getAttribute('data-hls'), mp4 = v.getAttribute('src');
  // hls.js を先に使う（Edge は「HLS をそのまま再生できるかも」と答えるのに実際は再生できなかった。2026-12-05 確認）
  if (window.Hls && Hls.isSupported()) {
    var hls = new Hls();
    hls.on(Hls.Events.ERROR, function (e, d) { if (d.fatal) { hls.destroy(); v.src = mp4; } });
    hls.loadSource(src); hls.attachMedia(v);
  } else if (v.canPlayType('application/vnd.apple.mpegurl')) {
    v.src = src;
    v.addEventListener('error', function () { if (v.src !== mp4) v.src = mp4; }, { once: true });
  }
});
</script>"""


def article_body(a, inline=False):
    """記事本文（ページとフィードで共通）。inline=True はフィード用に装飾を style 属性で入れる。"""
    ja = a["ja"]
    tr = ja.get("comments", {})
    out = []
    # 元スレへのリンクは上にも置く（画像や動画を見ないと分からない投稿があるため）
    st_top = ' style="font-size:0.9em"' if inline else ''
    out.append(f'<p class="srctop"{st_top}>🔗 元スレ: <a href="{html.escape(a["permalink"])}" rel="noopener">'
               f'r/{html.escape(a["subreddit"])} で開く</a></p>')
    if ja.get("context"):
        st = ' style="background:#f0eee8;padding:8px 12px"' if inline else ''
        out.append(f'<p class="context"{st}>💡 {text_html(ja["context"])}</p>')
    notes = ja.get("notes", {})

    def res(head, pairs, note_lines, cls="", first_notes=False):
        """1書き込み分: (訳 → 原文 → その部分の解説) を組の数だけ → 書き込み全体の解説。
        first_notes=True なら全体の解説を最初の組のすぐ後に出す（スレ主のタイトルの解説用）。
        フィードは CSS が効かないことが多いので inline で色を付ける。"""
        st_res = ' style="margin-left:1.5em;border-left:2px solid #ddd;padding-left:10px"' if (inline and cls == "reply") else ''
        st_en = ' style="color:#777;font-size:0.9em;border-left:3px solid #ddd;padding-left:8px"' if inline else ''
        st_nt = ' style="background:#f0eee8;font-size:0.9em"' if inline else ''

        def note_html(lines):
            return (f'<ul class="notes"{st_nt}>' + "".join(
                f"<li>{'📘 ' if inline else ''}{text_html(x)}</li>" for x in lines) + "</ul>") if lines else ""

        h = [f'<div class="res {cls}"{st_res}><div class="head">{head}</div>']
        for i, (ja_text, en_text, part_notes) in enumerate(pairs):
            h.append(f'<div class="body">{text_html(ja_text)}</div>')
            if en_text and en_text.strip() != (ja_text or "").strip():
                h.append(f'<div class="en" lang="en"{st_en}>{text_html(en_text)}</div>')
            if not a.get("over_18"):  # 閲覧注意のスレはコメントの画像も出さない
                h.append(comment_images(en_text, inline))
            h.append(note_html((note_lines if first_notes and i == 0 else []) + list(part_notes)))
        if not first_notes:
            h.append(note_html(note_lines))
        h.append("</div>")
        return "".join(h)

    # 名前は Reddit と同じ u/ユーザー名。スレ主には OP の印（5ch 風の「名無しさん」はやめた）
    st_op = ' style="color:#1565c0;font-weight:bold"' if inline else ''
    st_nm = ' style="color:#2e7d32;font-weight:bold"' if inline else ''

    def name(author, is_op, score=None):
        badge = f' <span class="op"{st_op}>OP</span>' if is_op else ''
        pts = f' ・ ⬆{score:,}' if score is not None else ''
        return f'<b{st_nm}>u/{html.escape(author or "[deleted]")}</b>{badge}{pts}'

    parts = ja.get("parts", {})

    def image_text(n):
        """n 枚目の画像から読み取った文字（OCR）の 訳 → 原文 → 解説。文字の無い画像は何も出さない。"""
        imgs = [m for m in a.get("media") or [] if m["type"] == "image"]
        en = imgs[n - 1].get("ocr") if n <= len(imgs) else ""
        if not en:
            return ""
        key = f"img{n}"
        st_h = ' style="color:#777"' if inline else ''
        head = f'<span class="imgtext"{st_h}>🖼 画像{n} の文字</span>' if len(imgs) > 1 else f'<span class="imgtext"{st_h}>🖼 画像の文字</span>'
        return res(head, pairs_of(tr.get(key, en), en, parts.get(key)), notes.get(key, []), "ocr")

    if "media" in a:  # 2026-12-05 以降に作った（または --media で取り直した）記事
        out.append(media_html(a, inline, image_text))
    else:
        if a.get("image"):
            out.append(f'<p><img class="post" src="{html.escape(a["image"])}" alt=""></p>')
        if a.get("video"):
            out.append(f'<p>🎥 <a href="{html.escape(a["permalink"])}" rel="noopener">動画は元スレで見られます</a></p>')
    if a.get("link") and not any(m["type"] == "embed" for m in a.get("media") or []):  # 埋め込んだ動画は下に元のリンクがある
        out.append(f'<p>🔗 <a href="{html.escape(a["link"])}" rel="noopener">{html.escape(a["link"][:80])}</a></p>')

    body1 = ja.get("body") or ""
    if body1 and parts.get("body"):
        # 1〜2文ずつに区切った本文は、タイトルを独立した組にする（タイトルの訳と解説を、本文の最初の文と混ぜない）
        post_pairs = [(ja.get("title", ""), a["title"], [])] + pairs_of(body1, a["selftext"], parts["body"])
    elif body1:
        post_pairs = pairs_of(body1, a.get("selftext") or "", parts.get("body"), prefix=a["title"])
    else:
        post_pairs = [(ja.get("title", ""), a["title"] + (("\n\n" + a["selftext"]) if a.get("selftext") else ""), [])]
    out.append(res(name(a.get("author"), True, a["score"]), post_pairs, notes.get("title", []), "post",
                   first_notes=len(post_pairs) > 1))
    for c in a["comments"]:
        out.append(res(name(c["author"], c["is_op"], c["score"]),
                       pairs_of(tr.get(c["id"], c["body"]), c["body"], parts.get(c["id"])),
                       notes.get(c["id"], [])))
        for r in c["replies"]:
            out.append(res(name(r["author"], r["is_op"], r["score"]),
                           pairs_of(tr.get(r["id"], r["body"]), r["body"], parts.get(r["id"])),
                           notes.get(r["id"], []), "reply"))
    out.append(f'<p class="src">元スレ: <a href="{html.escape(a["permalink"])}" rel="noopener">r/{html.escape(a["subreddit"])}'
               f'</a>（⬆{a["score"]:,} ・ 💬{a["num_comments"]:,}）</p>')
    return "\n".join(out)


def article_images(a):
    """記事のサムネイル・OGP に使う画像 URL の一覧（閲覧注意のスレは出さない）。"""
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


def article_og_meta(a, cfg):
    """Raindrop などのブックマーク・SNS 共有で記事画像がサムネイルになるよう OGP タグを作る。"""
    e = html.escape
    ja = a.get("ja") or {}
    desc_raw = ja.get("context") or ja.get("body") or f"r/{a.get('subreddit', '')}"
    desc = re.sub(r"\s+", " ", desc_raw).strip()[:160]
    base = (cfg.get("site_url") or "").rstrip("/")
    url = f'{base}/posts/{a["id"]}.html' if base else ""
    tags = [
        '<meta property="og:type" content="article">',
        f'<meta property="og:title" content="{e(ja.get("title") or a.get("title") or "")}">',
        f'<meta property="og:site_name" content="{e(cfg.get("site_title") or "")}">',
    ]
    if url:
        tags.append(f'<meta property="og:url" content="{e(url)}">')
    if desc:
        tags.append(f'<meta name="description" content="{e(desc)}">')
        tags.append(f'<meta property="og:description" content="{e(desc)}">')
    imgs = article_images(a)
    if imgs:
        for u in imgs[:4]:
            tags.append(f'<meta property="og:image" content="{e(u)}">')
        tags.append('<meta name="twitter:card" content="summary_large_image">')
        tags.append(f'<meta name="twitter:image" content="{e(imgs[0])}">')
    return "\n".join(tags) + "\n"


def page(title, body, cfg, depth=0, extra_head=""):
    up = "../" * depth
    return f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>{html.escape(title)}</title>
{extra_head}<link rel="alternate" type="application/atom+xml" title="{html.escape(cfg['site_title'])}" href="{up}feed.xml">
<style>{CSS}</style></head><body>
<header class="site"><a href="{up}index.html">{html.escape(cfg['site_title'])}</a><p>{html.escape(cfg['site_description'])}</p></header>
<main>{body}</main>{HLS_SCRIPT if 'data-hls=' in body else ''}</body></html>"""


def meta_line(a):
    tags = "".join(f'<span class="tag">{html.escape(t)}</span>' for t in a["ja"].get("tags", []))
    d = datetime.fromisoformat(a["published"]).astimezone(JST).strftime("%Y/%m/%d %H:%M")
    return f'<div class="meta">{tags} r/{html.escape(a["subreddit"])} ・ ⬆{a["score"]:,} ・ {d}</div>'


def on_actions():
    """GitHub Actions（公開リポジトリの中の tool/ から動いている）なら True。"""
    return ARTICLES.resolve() == (SITE / "data").resolve()


def import_from_site():
    """GitHub Actions が作った記事（site/data/）を、この PC の data/articles/ に取り込む。"""
    ARTICLES.mkdir(parents=True, exist_ok=True)
    for f in (SITE / "data").glob("*.json"):
        dst = ARTICLES / f.name
        # GitHub で訳し直した記事は同じファイル名のこともあるので、新しければ上書きする
        if not dst.exists() or published_of(f) > published_of(dst):
            shutil.copy2(f, dst)
    dedupe(ARTICLES)
    if (SITE / "skipped.json").exists() and (ARTICLES.parent / "skipped.json").exists():
        both = set(json.loads((SITE / "skipped.json").read_text(encoding="utf-8")))
        both |= set(json.loads((ARTICLES.parent / "skipped.json").read_text(encoding="utf-8")))
        (ARTICLES.parent / "skipped.json").write_text(json.dumps(sorted(both)), encoding="utf-8")
    elif (SITE / "skipped.json").exists():
        shutil.copy2(SITE / "skipped.json", ARTICLES.parent / "skipped.json")


def export_to_site():
    """記事の元データ・除外リスト・プログラムを公開リポジトリへ。
    元データはバックアップ兼「引っ越し用の元データ」。プログラムは GitHub Actions が毎朝動かす。"""
    (SITE / "data").mkdir(exist_ok=True)
    for f in ARTICLES.glob("*.json"):
        shutil.copy2(f, SITE / "data" / f.name)
    # 訳し直しで消えた古いファイルを公開側からも消す（取り込みは先に済んでいるので、ここに無いものは不要）
    keep = {f.name for f in ARTICLES.glob("*.json")}
    for f in (SITE / "data").glob("*.json"):
        if f.name not in keep:
            f.unlink()
    if (ARTICLES.parent / "skipped.json").exists():
        shutil.copy2(ARTICLES.parent / "skipped.json", SITE / "skipped.json")
    (SITE / "tool").mkdir(exist_ok=True)
    for name in TOOL_FILES:
        shutil.copy2(ROOT / name, SITE / "tool" / name)
    (SITE / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "daily.yml", SITE / ".github" / "workflows" / "daily.yml")
    # スマホの HTTP Shortcuts に貼るスクリプト。スマホのブラウザで開いてコピーできるよう公開する
    for src, dst in (("phone_shortcut.js", "phone-script.txt"), ("phone_diag.js", "phone-diag.txt")):
        if (ROOT / src).exists():
            shutil.copy2(ROOT / src, SITE / dst)
    make_phone_zip()


def make_phone_zip():
    """HTTP Shortcuts に「URL から読み込む」だけで入る設定ファイルを作る。
    形式は、エミュレーターで実際に書き出したものに合わせた（変数は ID でひも付く。共有は isShareText）。
    トークンは入れない（公開されるため）。読み込み後にスマホで github_token の値を入れる。"""
    src = ROOT / "phone_shortcut.js"
    if not src.exists():
        return
    import zipfile
    ids = {"shared_url": "5b0c1a7e-3d52-4c1f-9a53-7e1f0c2b8a01",
           "github_token": "5b0c1a7e-3d52-4c1f-9a53-7e1f0c2b8a02"}
    code = src.read_text(encoding="utf-8")
    for name, vid in ids.items():
        code = code.replace(f"getVariable('{name}')", f'getVariable(/*[variable]*/"{vid}"/*[/variable]*/)')
    data = {
        "categories": [{"id": "5b0c1a7e-3d52-4c1f-9a53-7e1f0c2b8a10", "name": "My Shortcuts", "shortcuts": [{
            "codeOnPrepare": code, "excludeFromFileSharing": True, "executionType": "scripting",
            "iconName": "flat_color_lightbulb_5", "id": "5b0c1a7e-3d52-4c1f-9a53-7e1f0c2b8a20",
            "name": "海外まとめ"}]}],
        "compatibilityVersion": 90,
        "variables": [{"id": ids["shared_url"], "isShareText": True, "key": "shared_url"},
                      {"id": ids["github_token"], "key": "github_token", "value": ""}],
        "version": 92}
    with zipfile.ZipFile(SITE / "kaigai-shortcut.zip", "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("shortcuts.json", json.dumps(data, ensure_ascii=False, indent=1))


def main():
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    if not on_actions() and (SITE / "data").exists():
        import_from_site()
    arts = load()
    if SITE.exists():
        shutil.rmtree(SITE / "posts", ignore_errors=True)
    (SITE / "posts").mkdir(parents=True, exist_ok=True)

    for a in arts:
        body = (f'<article class="card"><h1>{html.escape(a["ja"]["title"])}</h1>{meta_line(a)}'
                f'{article_body(a)}</article><p class="pager"><a href="../index.html">← 記事一覧へ</a></p>')
        (SITE / "posts" / f'{a["id"]}.html').write_text(
            page(a["ja"]["title"], body, cfg, 1, article_og_meta(a, cfg)), encoding="utf-8")

    items = "".join(
        f'<div class="card"><h2><a href="posts/{a["id"]}.html">{html.escape(a["ja"]["title"])}</a></h2>{meta_line(a)}</div>'
        for a in arts)
    (SITE / "index.html").write_text(page(cfg["site_title"], items or "<p>まだ記事がありません</p>", cfg), encoding="utf-8")

    # Atom フィード（全文入り）
    base = cfg["site_url"].rstrip("/") + "/" if cfg["site_url"] else ""
    entries = []
    for a in arts[:cfg["feed_items"]]:
        link = f'{base}posts/{a["id"]}.html'
        tags = "".join(f'<category term="{html.escape(t)}"/>' for t in a["ja"].get("tags", []))
        entries.append(f"""<entry>
<title>{html.escape(a["ja"]["title"])}</title>
<link href="{html.escape(link)}"/>
<id>urn:reddit:{a["id"]}</id>
<updated>{a["published"]}</updated>
{tags}
<content type="html">{html.escape(article_body(a, inline=True))}</content>
</entry>""")
    updated = arts[0]["published"] if arts else datetime.now(timezone.utc).isoformat(timespec="seconds")
    feed = f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<title>{html.escape(cfg["site_title"])}</title>
<subtitle>{html.escape(cfg["site_description"])}</subtitle>
<link href="{html.escape(base or "./")}"/>
<link rel="self" href="{html.escape(base + "feed.xml")}"/>
<id>{html.escape(base or "urn:kaigai-matome-feed")}</id>
<updated>{updated}</updated>
<author><name>{html.escape(cfg["site_title"])}</name></author>
{"".join(entries)}
</feed>"""
    (SITE / "feed.xml").write_text(feed, encoding="utf-8")

    (SITE / ".nojekyll").touch()  # GitHub Pages に余計な変換をさせない
    if not on_actions():
        export_to_site()
    print(f"site/ に {len(arts)} 記事を書き出しました（フィードは {min(len(arts), cfg['feed_items'])} 件）")
    if not cfg["site_url"]:
        print("※ config.json の site_url が空なので、フィード内のリンクは相対パスです（公開後に設定）")


if __name__ == "__main__":
    main()
