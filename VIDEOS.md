# 動画管理台帳（ステータス別フォルダ連動）

## 📂 フォルダ構成（エクスプローラーでファイルを移動するだけで自動連動します）
- **`1_ネタ倉庫/`** : 自動収集された海外ヒップホップ元動画 (`.mp4`) ＋ 切り抜き企画シート (`.md`)
- **`2_未投稿ストック/`** : 完成したショート動画 (`.mp4`) ＋ コピペ用 `_投稿文.txt`
- **`3_公開済み/`** : YouTubeに投稿し終わった動画（`2_未投稿ストック/` からここへ移動するだけで公開済みに更新）
- **`4_ボツ置き場/`** : イマイチだった動画（`2_未投稿ストック/` からここへ移動するだけでボツ扱い＆再生成防止）

基本コマンド:
- 自動ネタ収集〜解析〜動画生成まで一括実行: `python main.py run`
- 投稿済み動画のアナリティクス取得（再生数・維持率）: `python main.py stats`
- フォルダ移動の反映＆台帳を最新化する: `python main.py status`
- コマンドで公開済みに移動する: `python main.py status --publish <IDまたはファイル名>`
- コマンドで未投稿に戻す: `python main.py status --draft <IDまたはファイル名>`
- コマンドでボツ置き場へ移動する: `python main.py status --trash <IDまたはファイル名>`

## 🟢 公開済み（Uploaded / Published）: 7 本 [`3_公開済み/`]

| ID | 種別 | ファイル名 | タイトル | 再生数 | 維持率 | 高評価 | コメント | YouTube | 公開/記録日時 |
|---:|:---:|---|---|---:|---:|---:|---:|---|---|
| 1 | 単発 | `001_エミネムが子供たちへ贈るシュールなアドバイス集.mp4` | エミネムが子供たちへ贈るシュールなアドバイス集 | 15,279 | - | 198 | 2 | [yHnH7dHTRVM](https://youtube.com/shorts/yHnH7dHTRVM) | 2026-11-20 05:18:34 |
| 6 | 単発 | `006_エミネムを完封した相手が実は〇〇歳だった話.mp4` | エミネムを完封した相手が実は〇〇歳だった話 | 8 | - | - | - | [IjUMkMg7118](https://youtube.com/shorts/IjUMkMg7118) | 2026-11-20 05:18:34 |
| 20 | 単発 | `020_50セントとの大物対決でまさかのお願い.mp4` | 50セントとの大物対決でまさかのお願い | 1,758 | - | 9 | - | [C1N8gPhSJtA](https://youtube.com/shorts/C1N8gPhSJtA) | 2026-11-19 09:20:32 |
| 22 | TOP5 | `019_カニエの伝説_放送事故名言TOP5.mp4` | カニエの伝説 放送事故＆名言TOP5 | - | - | - | - | - | 2026-11-19 09:20:45 |
| 24 | 単発 | `024_ドレイクが隠し子のDNAテストでまさかの〇〇だった話.mp4` | ドレイクが隠し子のDNAテストでまさかの〇〇だった話 | 78 | - | - | - | [cQihv60JDBs](https://youtube.com/shorts/cQihv60JDBs) | 2026-11-20 05:18:34 |
| 26 | 単発 | `026_ドレイクが〇〇と暴露された瞬間の反応.mp4` | ドレイクが〇〇と暴露された瞬間の反応 | - | - | - | - | [A9TelG2Kca0](https://youtube.com/shorts/A9TelG2Kca0) | 2026-11-20 05:41:33 |
| 30 | 単発 | `030_大物ラッパーが高校時代の先生の思い出をうっかり激白した話.mp4` | 大物ラッパーが高校時代の先生の思い出をうっかり激白した話 | - | - | - | - | [wVO7OmNudro](https://youtube.com/shorts/wVO7OmNudro) | 2026-11-20 05:41:33 |

## 📝 下書き（完成・未公開 / Draft）: 6 本 [`2_未投稿ストック/`]

| ID | 種別 | ファイル名 | タイトル | 上部見出し | スコア | 元動画 |
|---:|:---:|---|---|---|---:|---|
| 5 | 単発 | `005_エミネムが家を追い出され窓から不法侵入した日.mp4` | エミネムが家を追い出され窓から不法侵入した日 | 家を追い出された日 | 95 | `vvSySR8RdzY` |
| 8 | 単発 | `008_エミネムがオスカーのステージで冷や汗をかいた裏側.mp4` | エミネムがオスカーのステージで冷や汗をかいた裏側 | オスカーでの大失態 | 98 | `vvSySR8RdzY` |
| 11 | 単発 | `011_レブロンの移籍についてデイヴィッド・レターマンが放った辛辣な一言.mp4` | レブロンの移籍についてデイヴィッド・レターマンが放った辛辣な一言 | レブロン移籍論争 | 95 | `fBt37Y4-4pI` |
| 12 | 単発 | `012_レターマン番組出演でのエミネムによる毒舌すぎる子供へのアドバイスTOP10.mp4` | レターマン番組出演でのエミネムによる毒舌すぎる子供へのアドバイスTOP10 | エミネムの毒舌人生論 | 98 | `7FIQQVWNE1U` |
| 14 | 単発 | `014_カニエ・ウェストの伝説的すぎる生放送ハプニング.mp4` | カニエ・ウェストの伝説的すぎる生放送ハプニング | 歴史に残る放送事故 | 98 | `ozzoeMs9ks0` |
| 19 | 単発 | `019_伝説の放送事故発言とカニエの本音.mp4` | 伝説の放送事故発言とカニエの本音 | ブッシュ大統領発言 | 98 | `ozzoeMs9ks0` |

<details>
<summary>📋 手動投稿用コピペ素材（各動画隣の `_投稿文.txt` と同じ内容）を開く</summary>

### ID 5: `005_エミネムが家を追い出され窓から不法侵入した日.mp4`
- **タイトル**: `エミネムが家を追い出され窓から不法侵入した日 #Shorts`
- **上部2段見出し**: `家を追い出された日` / **CTA**: `-`
- **概要欄**:
```text
無一文だったエミネムが自宅から締め出され、窓から不法侵入して眠った翌日にドクター・ドレーへと繋がる運命の出会いを果たした衝撃のサクセスストーリー。

元動画: https://www.youtube.com/watch?v=vvSySR8RdzY&t=715s
※本動画は元動画の一部を編集して紹介するものです。

#家賃 #不法侵入 #窓 #Shorts
```

### ID 8: `008_エミネムがオスカーのステージで冷や汗をかいた裏側.mp4`
- **タイトル**: `エミネムがオスカーのステージで冷や汗をかいた裏側 #Shorts`
- **上部2段見出し**: `オスカーでの大失態` / **CTA**: `-`
- **概要欄**:
```text
エミネムが伝説のオスカー出演時に直面した、誰にも予想できなかったマイク脱落トラブルを赤裸々に告白する。完璧なリハーサルの裏で起きた冷や汗もののエピソード。

元動画: https://www.youtube.com/watch?v=vvSySR8RdzY&t=1869s
※本動画は元動画の一部を編集して紹介するものです。

#オスカー #ステージ #マイクパック #Shorts
```

### ID 11: `011_レブロンの移籍についてデイヴィッド・レターマンが放った辛辣な一言.mp4`
- **タイトル**: `レブロンの移籍についてデイヴィッド・レターマンが放った辛辣な一言 #Shorts`
- **上部2段見出し**: `レブロン移籍論争` / **CTA**: `-`
- **概要欄**:
```text
ジェイ・Zとデヴィッド・レターマンがNBAスターのレブロン・ジェームズの去就について議論する場面。レターマンが地方都市のファン心情を熱く語る姿と、オーナー側の視点を持つジェイ・Zの絶妙な掛け合いが見どころ。

元動画: https://www.youtube.com/watch?v=fBt37Y4-4pI&t=142s
※本動画は元動画の一部を編集して紹介するものです。

#レブロン #クリーブランド #裏切り #Shorts
```

### ID 12: `012_レターマン番組出演でのエミネムによる毒舌すぎる子供へのアドバイスTOP10.mp4`
- **タイトル**: `レターマン番組出演でのエミネムによる毒舌すぎる子供へのアドバイスTOP10 #Shorts`
- **上部2段見出し**: `エミネムの毒舌人生論` / **CTA**: `-`
- **概要欄**:
```text
レターマンの番組に登場したエミネムが、子供たちへ送る最高にシニカルでユーモア溢れるアドバイスTOP10をすべて一挙に紹介。予測不能な名言と最後の毒舌のオチまで完璧に構成された必見のロングクリップです。

元動画: https://www.youtube.com/watch?v=7FIQQVWNE1U&t=32s
※本動画は元動画の一部を編集して紹介するものです。

#エミネム #アドバイス #タトゥー #Shorts
```

### ID 14: `014_カニエ・ウェストの伝説的すぎる生放送ハプニング.mp4`
- **タイトル**: `カニエ・ウェストの伝説的すぎる生放送ハプニング #Shorts`
- **上部2段見出し**: `歴史に残る放送事故` / **CTA**: `-`
- **概要欄**:
```text
テレビ生放送でジョージ・W・ブッシュについて放った問題発言から、自身を神と称する強烈なエピソードまで、カニエの予測不能な暴走をまとめた伝説のシーン。

元動画: https://www.youtube.com/watch?v=ozzoeMs9ks0&t=60s
※本動画は元動画の一部を編集して紹介するものです。

#気にしてない #天才 #神 #Shorts
```

### ID 19: `019_伝説の放送事故発言とカニエの本音.mp4`
- **タイトル**: `伝説の放送事故発言とカニエの本音 #Shorts`
- **上部2段見出し**: `ブッシュ大統領発言` / **CTA**: `-`
- **概要欄**:
```text
テレビ生放送での過激な発言からレディー・ガガへの毒舌、そして「自分は神だ」と言い放つまでのカニエの圧倒的なカリスマ性と破天荒さが凝縮された最高傑作の切り抜き。

元動画: https://www.youtube.com/watch?v=ozzoeMs9ks0&t=50s
※本動画は元動画の一部を編集して紹介するものです。

#ブッシュ #黒人 #ガガ #Shorts
```

</details>

## ⏳ 未編集（作成予定・候補）: 20 本

| ID | 状態 | タイトル | 区間 | スコア | 元動画 |
|---:|:---:|---|---|---:|---|
| 7 | `candidate` | マイク・タイソンがハングオーバー撮影時のヤバすぎる私生活を告白 | 1535s〜1612s | 90 | `vvSySR8RdzY` |
| 9 | `candidate` | マイク・タイソンを変えた伝説のトレーナーの狂気 | 2186s〜2266s | 85 | `vvSySR8RdzY` |
| 10 | `planned` | タイソンとエミネムが互いにリスペクトを語り合う瞬間 | 2761s〜2854s | 92 | `vvSySR8RdzY` |
| 13 | `planned` | 2007年の若きケンドリック・ラマーが凄すぎるフリースタイルを披露 | 2s〜121s | 95 | `pBG6ozg-eWg` |
| 21 | `planned` | 王族との記念写真で変顔をする理由 | 664s〜730s | 90 | `ozzoeMs9ks0` |
| 23 | `planned` | スヌープドッグがニューヨークでやらかした伝説の事件 | 65s〜84s | 90 | `31VXPmZlD9w` |
| 25 | `planned` | あの2Pacが裁判の裏側を赤裸々に語った話 | 38s〜73s | 92 | `o9j8fs6SSfc` |
| 27 | `planned` | ケンドリックが放った〇〇というパワーワード | 341s〜361s | 92 | `pgWrYL4fEp8` |
| 28 | `planned` | エミネムが子供たちへ送った毒舌すぎるアドバイス | 148s〜185s | 92 | `x4cjvuk18vo` |
| 29 | `planned` | エミネムがガチの生放送でぶっこんだヤバすぎる発言 | 280s〜315s | 95 | `x4cjvuk18vo` |
| 31 | `planned` | 人気ラッパーがカメラの前で人生初の黒歴史をうっかり自白した話 | 943s〜963s | 96 | `UvJmjnngkG8` |
| 32 | `candidate` | オバマ前大統領について本音を聞かれた男のまさかの返答 | 115s〜138s | 82 | `VrFjxiQgq_4` |
| 33 | `planned` | 大物ラッパーの衝撃のイチャイチャ事情を暴露された話 | 141s〜175s | 90 | `VrFjxiQgq_4` |
| 34 | `planned` | 人気絶頂のラッパーがカメラの前でまさかの癖を告白した話 | 238s〜279s | 88 | `VrFjxiQgq_4` |
| 35 | `planned` | 真面目なインタビューで激昂した男が実は〇〇だった話 | 480s〜515s | 95 | `VrFjxiQgq_4` |
| 36 | `candidate` | 奇才ラッパーが人生で本当に嫌いな人間をガチで語った話 | 733s〜763s | 85 | `VrFjxiQgq_4` |
| 37 | `planned` | リルウェインがライブ前にまさかの〇〇を見ていた話 | 190s〜226s | 98 | `T_o6BmTb48A` |
| 38 | `planned` | リルウェインが新曲を作るたびに〇〇してしまう理由 | 226s〜261s | 90 | `T_o6BmTb48A` |
| 39 | `planned` | テリー・クルーズが下積み時代に〇〇だった話 | 0s〜34s | 92 | `r-Qrx-BMQSE` |
| 40 | `planned` | 伝説のバーニーマックを〇〇で即決した話 | 435s〜470s | 95 | `r-Qrx-BMQSE` |

## 🎧 収集済み元動画ソース一覧（[`1_ネタ倉庫/`]）: 14 本

| video_id | 状態 | 入手経路 | 元動画タイトル | 尺 |
|---|---|---|---|---:|
| `r-Qrx-BMQSE` | `analyzed` | `discover:news` | Terry Crews Went From Ice Cube’s Bodyguard To Hollywood Star I CLUB SHAY SHAY | 537s |
| `T_o6BmTb48A` | `analyzed` | `discover:popular` | Lil Wayne Talks Tha Carter V and Memorizing His Own Song Lyrics for Performances | 306s |
| `VrFjxiQgq_4` | `analyzed` | `discover:popular` | Tyler, The Creator Funny Moments | 828s |
| `UvJmjnngkG8` | `analyzed` | `discover:news` | Rappers SHOCKED By Nardwuar | 1021s |
| `x4cjvuk18vo` | `analyzed` | `discover:popular` | Eminem’s most savage moments | 364s |
| `pgWrYL4fEp8` | `analyzed` | `discover:news` | The Moment Akademiks Realizes Drake Lost Against Kendrick Lamar | 417s |
| `o9j8fs6SSfc` | `analyzed` | `discover:popular` | Full Interview: Tupac Outside Courthouse, N.Y. - November 29, 1994 (#2PacLegacy.net) | 512s |
| `Xcta-ROw8JM` | `analyzed` | `discover:news` | Drake Finally Speaks about Beef With Pusha T | 425s |
| `31VXPmZlD9w` | `analyzed` | `discover:news` | Prodigy Details His Beef With Tupac | 224s |
| `ozzoeMs9ks0` | `analyzed` | `PLJH5NfOl4cVk` | KANYE WEST FUNNIEST MOMENTS | 748s |
| `pBG6ozg-eWg` | `analyzed` | `PLJH5NfOl4cVk` | Kendrick Lamar Freestyle 2007 | 121s |
| `fBt37Y4-4pI` | `analyzed` | `PLJH5NfOl4cVk` | Jay-Z On Eminem And LeBron James | David Letterman | 396s |
| `7FIQQVWNE1U` | `analyzed` | `PLJH5NfOl4cVk` | Eminem's Top Ten Pieces Of Advice For The Kids | Letterman | 165s |
| `vvSySR8RdzY` | `analyzed` | `PLJH5NfOl4cVk` | Eminem | Hotboxin' with Mike Tyson | 2876s |
