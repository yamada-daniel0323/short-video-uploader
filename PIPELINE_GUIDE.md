# ショート動画パイプライン＆3チャンネル管理ガイド

最終整理日: 2026-11-29

このドキュメントは、**「現在稼働している最新の決定版パイプライン」**、**「3つの運営チャンネル別フォルダ」**、および**「過去に作成した旧パイプラインのアーカイブ（バズった時にいつでも復活できる保存場所）」**の一覧です。

---

## 1. 運営中の3チャンネル別フォルダ（`channels/`）

すべての企画・未投稿動画・公開済み動画は、`channels/` 配下の3チャンネル別フォルダで管理します。

| チャンネルフォルダ | YouTubeチャンネルURL | ジャンル・現在の主力パイプライン |
| :--- | :--- | :--- |
| **[channels/1_hiphopチャート/](file:///c:/Users/RD/dev/short-video-uploader/channels/1_hiphopチャート)** | `https://www.youtube.com/@hiphopチャート` | 海外HIPHOPのライブ奇跡・神対応・意外なエピソード<br>（最新v6ビルダー または v1単発字幕型） |
| **[channels/2_アニマルアイディア/](file:///c:/Users/RD/dev/short-video-uploader/channels/2_アニマルアイディア)** | `https://www.youtube.com/@アニマルアイディア` | 動物・猛獣の感動再会・衝撃ギャップ<br>（最新v6ビルダー：[build_animal_lion.py](file:///c:/Users/RD/dev/short-video-uploader/hiphop_short_builder/build_animal_lion.py)） |
| **[channels/3_HIPHOPメディア/](file:///c:/Users/RD/dev/short-video-uploader/channels/3_HIPHOPメディア)** | `https://www.youtube.com/@HIPHOPメディア` | ラッパーの伝説・ビーフ・制作秘話の解説<br>（最新v6ビルダー または v2 AI解説型） |

各チャンネルフォルダの中身は以下の3階層に統一されています：
- `1_ネタ・台本/` （JSON構成台本・元動画素材）
- `2_未投稿ストック/` （完成して投稿待ちのMP4と投稿文）
- `3_公開済み/` （YouTubeにアップロード完了したMP4と投稿文）

---

## 2. 【現役・決定版】3チャンネル共通ビルダー（`hiphop_short_builder/`）

現在メインで使用する、**3チャンネルすべてを1つのスクリプト（[build_video.py](file:///c:/Users/RD/dev/short-video-uploader/hiphop_short_builder/build_video.py)）で制作し、CapCutプロジェクト自動生成＋高画質MP4直接書き出し＋各チャンネルの `2_未投稿ストック/` への自動振り分け**を行う決定版パイプラインです。

- **3チャンネル共通ビルダー**: [build_video.py](file:///c:/Users/RD/dev/short-video-uploader/hiphop_short_builder/build_video.py)
  ```powershell
  cd c:\Users\RD\dev\short-video-uploader\hiphop_short_builder
  python build_video.py --config <台本JSON>
  ```
- **編集マニュアル（必読）**: [EDITING_MANUAL.md](file:///c:/Users/RD/dev/short-video-uploader/hiphop_short_builder/EDITING_MANUAL.md)
- **改善・運営メモ**: [PRODUCTION_MEMO.md](file:///c:/Users/RD/dev/short-video-uploader/hiphop_short_builder/PRODUCTION_MEMO.md)
- **動物・ギャップ系台本例**: [script_config_animal_lion.json](file:///c:/Users/RD/dev/short-video-uploader/hiphop_short_builder/script_config_animal_lion.json)
- **HIPHOPライブ系台本例**: [script_config_final.json](file:///c:/Users/RD/dev/short-video-uploader/hiphop_short_builder/script_config_final.json)
- **CapCutドラフト→MP4レンダラー**: [export_capcut_to_mp4.py](file:///c:/Users/RD/dev/short-video-uploader/hiphop_short_builder/export_capcut_to_mp4.py)

---

## 3. 旧パイプラインのアーカイブ一覧（`archive_pipelines/`）

過去に作成した5つの旧パイプラインは、**今後その方式で投稿した過去動画がバズった時にいつでも同じ編集スタイルを再利用できるよう、分かりやすい名前をつけて `archive_pipelines/` に完全保存**しています。

| アーカイブフォルダ名 | この方式で作られた主な公開動画 | 特徴・バズった時の復活方法 |
| :--- | :--- | :--- |
| **[v1_単発字幕切り抜き_エミネム2.2万再生型](file:///c:/Users/RD/dev/short-video-uploader/archive_pipelines/v1_単発字幕切り抜き_エミネム2.2万再生型)** | ・`エミネムの意外なアドバイス` (**2.2万再生**)<br>・`50セントとの大物対決でまさかのお願い` (**2,700再生**)<br>・`ドレイクが隠し子のDNAテストで〜` (1,200再生) | **【ナレなし・元動画の英語トーク＋日本語字幕＋2段タイトル型】**<br>`python main.py run --mode single` でそのまま実行可能。スナップショットも同フォルダに保存済み。 |
| **[v2_AI解説型_HIPHOPメディア初期型](file:///c:/Users/RD/dev/short-video-uploader/archive_pipelines/v2_AI解説型_HIPHOPメディア初期型)** | ・`拒絶された無名俳優を最強の主役に変えた執念 アイス・キューブ` (1,200再生)<br>・`大統領にも認められた伝説の白人ラッパー` (1,200再生)<br>・`21サヴェージが止めたドレイクの抗争` | **【Gemini自動台本＋全編AIナレーション解説型】**<br>`python main.py explain --url <URL>` で実行可能。 |
| **[v3_タイムアタック型_前半ナレ後半生音](file:///c:/Users/RD/dev/short-video-uploader/archive_pipelines/v3_タイムアタック型_前半ナレ後半生音)** | ・タイムアタック試作動画群 | **【前半12秒でAI高速状況説明 → 後半8秒で生音声オチ】**<br>`python main.py time-attack --url <URL>` で実行可能。 |
| **[v4_個別特化型_エミネム_カニエ_JuiceWRLD](file:///c:/Users/RD/dev/short-video-uploader/archive_pipelines/v4_個別特化型_エミネム_カニエ_JuiceWRLD)** | ・`Juice WRLDがたった4日で全米1位を獲った異常な方法`<br>・`カニエの伝説_放送事故名言TOP5`<br>・エミネム論争（ちびペン風） | 個別企画向けに作った専用スクリプト3本（`juice_wrld_pipeline.py`, `eminem_test_pipeline.py`, `kanye_prod_pipeline.py`）と台本を保管。 |
| **[v5_ペニー7ブロック初期試作](file:///c:/Users/RD/dev/short-video-uploader/archive_pipelines/v5_ペニー7ブロック初期試作)** | ・`緊張してた少女が突然エミネム顔負けのラップを披露` の初期試作版（v1〜v3） | 最新v6ビルダーに進化する前の初期試作スクリプト・4パターン比較キットを保管。 |
| **[work_過去テスト出力アーカイブ](file:///c:/Users/RD/dev/short-video-uploader/archive_pipelines/work_過去テスト出力アーカイブ)** | ・`TEST_ちびペン完全再現_エミネム論争.mp4` 等の未公開テスト出力 | ルートや `work/` に散乱していたテスト動画・実験フォルダを一括退避。 |
