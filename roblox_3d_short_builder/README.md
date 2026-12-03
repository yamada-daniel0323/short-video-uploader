# Three.js 3Dブロックアニメ自動ビルダー（v7 パイプライン）

Three.js 製の Roblox 風 3D ブロックアニメーションから、**ナレーション生成・尺自動同期・90s HIPHOPビート＆SE合成・1080×1920 30fps MP4書き出し・サムネイル生成・投稿文生成・チャンネル未投稿ストック配置**までを1コマンドで完結させる新パイプラインです。

## 特徴
- **著作権・元映像リスクゼロ**：3D映像・ビート・SE・ナレーションをすべてローカル生成。
- **生成AI動画クレジット不要**：Three.js + Playwright（GPU加速）+ FFmpeg による完全ローカルレンダリング。
- **実測尺の完全自動同期**：`edge-tts` で生成した各シーンMP3の長さを計測し、タイムライン・ビート・テロップをズレなく同期。

## 実行コマンド
```powershell
cd c:\Users\RD\dev\short-video-uploader\roblox_3d_short_builder
python -u build_3d_short.py --config configs/eminem_dre_1997.json
```

### オプション
- `--skip-tts`：既存の `audio/scene_*.mp3` を再利用して再書き出しを高速化
- `--no-copy`：`channels/<channel>/2_未投稿ストック/` への自動コピーを行わず `output/` のみに出力

## フォルダ構成
- `build_3d_short.py`：全自動ビルダー本体
- `configs/`：企画ごとのJSON設定（台本・ナレーション・サムネ文言・投稿文）
- `scenes/`：Three.js 3DシーンHTML（`?export=1` と `window.renderAt(t)` / `window.applyExternalConfig(cfg)` に対応）
- `output/<project_name>/`：生成されたMP4・サムネPNG・投稿文・音声

## 新しいラッパー企画を量産する手順
1. `configs/eminem_dre_1997.json` を複製して新企画JSONを作成（例：`configs/50cent_9shots.json`）。
2. `scenes/hiphop_eminem_dre.html` をベースに新キャラ・新シーンHTMLを `scenes/` に作成。
3. `python -u build_3d_short.py --config configs/<新企画>.json` を実行すると、完成MP4・サムネ・投稿文が対象チャンネルの `2_未投稿ストック/` まで自動出力されます。
