"""③ 台本作成（script.py）：AI臭とNGワードを排除した35〜45秒 script.json 生成."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from modules.config import log, resolve_path
from pipelines.common_gemini import call_gemini_json

NG_WORDS = [
    "ヤバすぎる", "ヤバい", "ってわけ", "なんだよね", "実はこれ", "皮肉な話",
    "時代の寵児", "伝説", "怪物", "化け物", "いかがでしたか", "衝撃の", "驚愕の",
    "まさに", "実は", "一体", "果たして",
]

UNNATURAL_PHRASES = [
    "作業を行う", "ある作業", "を開始した", "空いた4年間", "記憶から消去", "にしにした",
]

SCRIPT_PROMPT_TEMPLATE = """あなたは視聴維持率100%超えを狙うYouTubeショート専門の脚本家です。
以下の【抽出済みデータ】のみを使い、30〜42秒で完結する高密度な台本タイムライン（JSON）を作成してください。

【構成ルール（4〜7秒目の離脱防止・脱線＆尻切れ厳禁）】
1. タイムラインは `narration`（ナレーション）と `video_clip`（抽出済みの本人クリップ）を組み合わせて構成すること。
2. `narration` は全体で6〜8個（1個＝必ず1文のみ）に収め、1つのテーマだけで30〜42秒でスパッと終わらせること（別話題への脱線や水増しは厳禁）。
3. 【抽出済みデータ】の `facts` にある事実だけを繋いで書くこと。データにない感情描写・推測・感想の追加は厳禁。
4. 1文目（フック）にはアーティスト名を出さず、最も異常な事実だけを言い切ること。
5. 【維持率最重要（4〜7秒目の離脱防止）】2文目でもったいぶる表現（「しかもこれは実話だ」「一体誰なのか」等）や「この男の名は〇〇。」だけの名乗り文は禁止。2文目（開始4秒台）からアーティスト名を織り込みつつ即座に本編の具体的な行動・核心に入ること（例：「アイス・キューブは映画の撮影現場で…」）。
6. `video_clip` の直前のナレーションは、クリップの中身をネタバレしすぎず「実際の発言・映像を見たくなるフリ」で止めること。途中でオチを出し切って残りの尺で無関係な別話題へ脱線するのは絶対禁止。
7. 最終文は一般的な「まとめ」を禁止し、1文目のフックと対になる皮肉な結末・決定的証拠・痛烈な一言で綺麗にフックを回収してスパッと切ること。
8. 各 `narration` には、その1文に合う英語の画像検索クエリ（`visual_query`）を必ず付けること。

【文体・NGワード・不自然表現排除ルール】
・トーンは「淡々と事実を突きつける語り口（〜した。〜だった。〜と言い放った。）」で統一する。直訳調の硬い言い回し（「〜を開始した」「〜作業を行う」「空いた〜の時間に」）やニュース原稿の敬語（〜されました、〜知られています）は禁止。
・ラップ未経験者でも直感でわかる自然な日本語のみ使い、HIPHOPスラングを説明なしに使わないこと。
・以下の【禁止ワード】は1文字たりとも使用しないこと：
  「ヤバすぎる」「ヤバい」「〜ってわけ」「〜なんだよね」「実はこれ」「皮肉な話」「時代の寵児」「伝説」「怪物」「化け物」「いかがでしたか」「衝撃の」「驚愕の」「まさに」「実は」「一体」「果たして」
・不自然な翻訳調（「作業を行う」「ある作業」「を開始した」「記憶から消去」）や `speak_text` の読み仮名ミス（「目にした→めにしにした」等）を絶対に出さないこと。

【抽出済みデータ】
{facts_json}

以下のJSON形式のみで返答してください。
・1文目（is_hook=true）は画面中央3段積み上げ表示＆1段ごとに素材を切り替えるため、`hook_parts`に5〜8文字ずつ3つのフレーズと、それぞれ異なる英語画像検索クエリ（`visual_query`）を入れてください。
・2文目以降の各ナレーションは画面中央に1行ずつ表示＆テロップごとに背景を切り替えるため、`chunks` に **必ず13文字以内（最大でも15文字以内）** の短い1行フレーズと個別の `visual_query` を入れてください。
・【素材ルール（本人素材最優先・フリー素材最小限）】
  - 動画の主役は「本人映像」「関連する実在人物・作品映像」です。無関係なフリー素材画像の連発を防ぐため、**本人や登場人物が語る場面・一般的な行動や感情・抽象的状況（「〜と語った」「〜に抜擢した」「才能に目をつけた」等）の `visual_query` にはフリー素材検索語を書かず `"self_video"` を指定してください**。
  - フリー画像検索（具体的な英語1〜2語）や実在人物写真検索（実在の英語フルネーム、例: `"John Singleton"`, `"Tupac Shakur"`, `"Bernie Mac"`）は、**1動画あたり合計 3〜5箇所（フックの1〜2箇所＋どうしても必要な実在人物・具体物のみ）** に絞ってください。
  - また、元動画以外にも本人や関連作品の映像（ライブ映像、関連MV、映画トレイラー、関連インタビュー等）を追加収集できるよう、ルートJSONに **`"broll_queries"`**（YouTube検索用の短い英語クエリ2件。例: `["John Singleton Boyz n the Hood trailer", "Ice Cube Tupac interview live"]`）を必ず出力してください。
・`music_clip`（代表曲MVのショート再生区間、`LyricJa` は20文字以内、`LyricEn` は50文字以内、尺 `dur` は `2.8〜3.4秒`）を **1つ** 入れてください。ただし **フック直後（2文目・開始4〜8秒目）には絶対に置かず、必ず本編の核心に入った後の中盤（ナレーション3〜4文目以降）に配置すること**。
・`speak_text`にはVOICEVOXが読み間違えないよう、年代・数字・英語・同音異読の漢字［例：沈めた→しずめた、行った→おこなった/いった］を文脈どおりの自然なひらがな/カタカナにした読み仮名を入れること。
・動画全体のBGMをストーリー内容・雰囲気に合わせて変えるため、`"bgm_mood"`（`"laid_back_west_coast"` / `"upbeat_story"` / `"emotional_struggle"` / `"dark_beef"` / `"classic_boombap"` / `"modern_trap"` から1つ）と、その内容・登場アーティストに合うインストBGMの英語YouTube検索クエリ `"bgm_query"` をルートに出力すること（例：ユーモラスな若い頃の逸話なら `"Ice Cube You Know How We Do It instrumental"`、シリアスな苦境・感動系なら `"2Pac Changes instrumental"`、緊迫したビーフ・事件系なら `"Kendrick Lamar Meet the Grahams instrumental"`）。
・あわせて投稿用の **概要欄・ハッシュタグ・サムネイル設計** をルートに出力すること:
  - `"description"`: 動画の注目ポイント・登場人物や作品の背景を分かりやすく要約し、最後に視聴者がコメントしたくなる問いかけを1行添えた概要欄本文（3〜5行、禁止ワード不可）。
  - `"hashtags"`: 登場アーティスト（日本語＋英語）、関連人物・作品名、ジャンルを含む固有ハッシュタグ配列（5〜7個、最後に `"#Shorts"`）。
  - `"thumbnail"`: サムネイル用3段キャッチコピーと推奨フレーム秒数・構図コンセプト（動画を開きたくなる強いコントラストを意識、禁止ワード不可）:
{{
  "title": "ショート動画タイトル（禁止ワード不可）",
  "description": "動画の見どころ要約（3〜5行）＋視聴者への問いかけ1行（禁止ワード不可）",
  "hashtags": ["#アーティスト名", "#ArtistEnglish", "#関連人物や作品名", "#HIPHOP", "#Shorts"],
  "thumbnail": {{
    "catch_top": "上段コピー（白文字・5〜8文字）",
    "catch_mid": "中段コピー（黄文字・5〜9文字）",
    "catch_main": "下段メインコピー（赤文字・6〜10文字）",
    "sec": 2.0,
    "concept": "サムネイルの構図・表情・狙いの説明"
  }},
  "bgm_mood": "laid_back_west_coast | upbeat_story | emotional_struggle | dark_beef | classic_boombap | modern_trap",
  "bgm_query": "English instrumental BGM search query matching the episode tone and artist",
  "broll_queries": ["English YouTube query for artist/topic footage 1", "English YouTube query 2"],
  "timeline": [
    {{
      "type": "narration",
      "is_hook": true,
      "disp_text": "1文目の結合テキスト",
      "speak_text": "ひらがな・カタカナ中心の読みテキスト",
      "hook_parts": [
        {{"disp_text": "上段5〜8文字", "speak_text": "じょうだんのよみ、", "visual_query": "distinct query 1"}},
        {{"disp_text": "中段5〜8文字", "speak_text": "ちゅうだんのよみ、", "visual_query": "distinct query 2"}},
        {{"disp_text": "下段5〜8文字", "speak_text": "げだんのよみ。", "visual_query": "distinct query 3"}}
      ],
      "visual_query": "English image search query"
    }},
    {{
      "type": "narration",
      "is_hook": false,
      "disp_text": "通常の1文テキスト",
      "speak_text": "よみあげてきすと。",
      "chunks": [
        {{"disp_text": "13文字以内", "speak_text": "ぜんはんのよみ、", "visual_query": "chunk query 1"}},
        {{"disp_text": "13文字以内", "speak_text": "こうはんのよみ。", "visual_query": "chunk query 2"}}
      ],
      "visual_query": "English image search query"
    }},
    {{
      "type": "music_clip",
      "query": "Artist Name Most Famous Song official music video",
      "ss": 15.0,
      "dur": 3.0,
      "lines": [
        {{"rel_s": 0.0, "rel_e": 1.5, "en": "Lyrics line 1 (<=50 chars)", "ja": "♪『曲名』(<=20文字)"}},
        {{"rel_s": 1.5, "rel_e": 3.0, "en": "Lyrics line 2 (<=50 chars)", "ja": "曲の雰囲気や一行訳(<=18文字)"}}
      ]
    }},
    {{
      "type": "video_clip",
      "clip_id": "clip_1"
    }}
  ]
}}
"""


def find_ng_words(script_data: dict[str, Any]) -> list[str]:
    found: list[str] = []
    texts = [
        str(script_data.get("title", "")),
        str(script_data.get("description", "")),
    ]
    thumb = script_data.get("thumbnail") or {}
    if isinstance(thumb, dict):
        for k in ("catch_top", "catch_mid", "catch_main", "concept"):
            texts.append(str(thumb.get(k, "")))
    for item in script_data.get("timeline", []):
        if item.get("type") == "narration":
            texts.append(str(item.get("disp_text", "")))
            texts.append(str(item.get("speak_text", "")))
            for sub in (item.get("hook_parts") or []) + (item.get("chunks") or []):
                texts.append(str(sub.get("disp_text", "")))
                texts.append(str(sub.get("speak_text", "")))
    joined = "\n".join(texts)
    for w in NG_WORDS + UNNATURAL_PHRASES:
        if w in joined:
            found.append(w)
    return found


def run_script(facts_data: dict[str, Any], job_dir: Path, max_retries: int = 2) -> dict[str, Any]:
    # プロンプトへ渡すデータから不要なローカルパスを除外してスッキリさせる
    clean_facts = {k: v for k, v in facts_data.items() if k not in ("source_mp4", "source_url")}
    base_prompt = SCRIPT_PROMPT_TEMPLATE.format(facts_json=json.dumps(clean_facts, ensure_ascii=False, indent=2))
    prompt = base_prompt

    last_data: dict[str, Any] = {}
    for attempt in range(max_retries + 1):
        data = call_gemini_json(prompt, prefer_pro=True)
        last_data = data
        ng = find_ng_words(data)
        nar_count = sum(1 for x in data.get("timeline", []) if x.get("type") == "narration")
        if not ng and 5 <= nar_count <= 10:
            break
        log.warning("台本検証リトライ (%d): ng=%s, nar_count=%d", attempt + 1, ng, nar_count)
        prompt = (
            base_prompt
            + f"\n\n【前回出力の修正指示】禁止ワード {ng} が含まれているか、ナレーション数({nar_count})が範囲外です。"
            + "必ず禁止ワードを完全に排除し、narrationを6〜9個で再生成してください。"
        )

    out_json = job_dir / "script.json"
    out_json.write_text(json.dumps(last_data, ensure_ascii=False, indent=2), encoding="utf-8")
    return last_data


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--facts", required=True)
    ap.add_argument("--job-dir", required=True)
    args = ap.parse_args()
    facts = json.loads(resolve_path(args.facts).read_text(encoding="utf-8"))
    res = run_script(facts, resolve_path(args.job_dir))
    print(json.dumps(res, ensure_ascii=False, indent=2))
