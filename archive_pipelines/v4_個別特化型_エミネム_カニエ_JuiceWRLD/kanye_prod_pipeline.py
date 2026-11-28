"""本番運用・解説型パイプライン第1弾：カニエ・ウェスト（Clip #70 素材使用）。

使い方:
  python pipelines/kanye_prod_pipeline.py
"""
from __future__ import annotations

from pathlib import Path

from modules.config import resolve_path
from pipelines.explainer_engine import NarGroup, NarPart, RealSpec, render_explainer_video


def run_kanye_prod_pipeline() -> Path:
    srcs = {
        "kanye": resolve_path("work/kanye_explainer/assets/ozzoeMs9ks0_clip.mp4"),
    }
    bgm_m4a = resolve_path("work/bgm/Hip_Hop_Rap_Instrumental_Crying_Over_You_christophermorrow_N.m4a")
    build_dir = resolve_path("work/kanye_explainer/build")
    out_mp4 = resolve_path("2_未投稿ストック/070_総資産数千億円の男がジャグジーを作らなかった理由_カニエウェスト.mp4")

    # 他チャンネルロゴ(@dripped.tv / Dripped TV)を下部105pxトリムで完全除去
    cb = 105

    items: list[NarGroup | RealSpec] = [
        # 1. 冒頭3行フック
        NarGroup([
            NarPart("そうしさん、すうせんおくえんのおとこが、", "総資産数千億円の男が", "kanye", 1.5, "full_clear", style="HookWhite", pos=(540, 800), crop_bottom=cb),
            NarPart("ジャグジーを、", "ジャグジーを", "kanye", 19.8, "full_clear", style="HookYellow", pos=(540, 950), crop_bottom=cb),
            NarPart("つくらなかった、しょうげきのりゆう。", "作らなかった衝撃の理由", "kanye", 11.5, "full_clear", style="HookWhite", pos=(540, 1100), crop_bottom=cb),
        ], is_hook=True),

        # 2. 導入
        NarGroup([
            NarPart("せかいてきラッパー、カニエ・ウェスト。", "世界的ラッパー\\Nカニエ・ウェスト", "kanye", 2.0, crop_bottom=cb),
            NarPart("だいごうていにすみながらも、あるいがいなこだわりがありました。", "大豪邸に住みながらも\\N意外なこだわりがありました", "kanye", 12.0, crop_bottom=cb),
        ], se_before=True),

        # 3. 動画付き音声①：自宅プール＆ジャグジーのトーク（1.70s〜16.65s）
        RealSpec("kanye", 1.70, 14.95, [
            (0.0, 2.50, "When's the last time you used the pool?", "最後にプールを使ったのはいつ？"),
            (2.50, 5.50, "I've never used our pool, actually.", "実は一度も使ったことがないんだ"),
            (5.50, 9.80, "Can you believe that? But I love our pool.", "信じられる？でも気に入ってるよ"),
            (9.80, 14.95, "We don't have a jacuzzi. Can you believe we don't have a jacuzzi?", "ジャグジーもないんだ。信じられる？"),
        ], is_music=False, fade_out=0.25, crop_bottom=cb),

        # 4. 展開
        NarGroup([
            NarPart("じつはかれ、おかねにシビアないちめんがあり、", "実は彼、お金にシビアな一面があり", "kanye", 17.5, crop_bottom=cb),
            NarPart("かこには、じぶんのヒットきょくにからめて、こんなほんねをかたりました。", "自身のヒット曲に絡めて\\Nこんな本音を語りました", "kanye", 29.0, crop_bottom=cb),
        ], se_before=True),

        # 5. 動画付き音声②：『Gold Digger』引用ジョーク（19.70s〜26.30s）
        RealSpec("kanye", 19.70, 6.60, [
            (0.0, 3.10, "I'm not saying she's a gold digger,", "金目当てとは言わないが"),
            (3.10, 6.60, "I just haven't seen her with a broke...", "貧乏人と付き合うのは見たことがない"),
        ], is_music=False, fade_out=0.20, crop_bottom=cb),

        # 6. 解説 → 本人の極貧告白
        NarGroup([
            NarPart("さらにばんぐみのさいごには、じしんのかこについて、こうあかします。", "さらに番組の最後には\\N自身の過去をこう明かします", "kanye", 30.0, crop_bottom=cb),
        ]),
        RealSpec("kanye", 36.20, 1.85, [
            (0.0, 1.85, "He's really broke. I've been broke.", "俺は本当に貧乏だったんだ"),
        ], is_music=False, fade_out=0.20, crop_bottom=cb),

        # 7. 結び
        NarGroup([
            NarPart("ごくひんじだいをけいけんしたからこそ、", "極貧時代を経験したからこそ", "kanye", 4.5, crop_bottom=cb),
            NarPart("どんなにせいこうしてもむだづかいをしない、カニエらしいいちめんでした。", "成功しても無駄遣いをしない\\Nカニエらしい一面でした", "kanye", 22.5, crop_bottom=cb),
        ]),
    ]

    return render_explainer_video(items=items, srcs=srcs, bgm_m4a=bgm_m4a, build_dir=build_dir, out_mp4=out_mp4)


if __name__ == "__main__":
    run_kanye_prod_pipeline()
