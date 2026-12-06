# 読みやすさハーネス（導入キット）

版 1.1（2026-12-06）　提供元: 福原玄　リポジトリ: https://github.com/leadlea/ai-readability-harness

AI エージェントが書く文章は、人には読みにくくなりやすい。このキットは、その原因を調べた論文の知見を、エージェントの規則と検査に変えたものです。Kiro で使えます。Claude Code 向けの手順も付けました。

説明の全体は `guide.html` にあります。ブラウザで開いてください。

解説記事（Qiita）: [AIの文章はなぜ読みにくいのか ― 論文の6つの原因を、Kiro と Claude Code のハーネスで抑える](https://qiita.com/mjof8673/items/ba65eb795c7ed621d6de)

## 中身

| パス | 役割 |
|---|---|
| `guide.html` | 導入ガイド（論文の解説、設計、導入手順、効果の確かめ方） |
| `kiro/steering/readability.md` | 規則。エージェントが常に読み込む |
| `kiro/hooks/readability.py` | 検査スクリプト。依存なし、Python 3.9 以上 |
| `kiro/hooks/readability.json` | Kiro のフックの設定 |
| `kiro/readability/allow.txt` | 許可リスト（空）。自社の正式名称を書く |
| `claude-code/settings.hooks.json` | Claude Code のフックの設定 |
| `evaluation/reading-test.md` | 導入の前後を比べる読解テストのひな形 |
| `samples/before.md`、`samples/after.md` | 動作を確かめるための見本 |

## Kiro への導入（目安は30分）

前提として、Kiro CLI（V3）と python3 が必要です。最初にリポジトリを取得し、そのフォルダで次の順に実行します。

```sh
# 0. 取得する
git clone https://github.com/leadlea/ai-readability-harness.git
cd ai-readability-harness

# 1. 同じ名前のファイルが既にないかを確かめる（何も表示されなければ次へ）
ls ~/.kiro/steering/readability.md ~/.kiro/hooks/readability.py ~/.kiro/hooks/readability.json ~/.kiro/readability 2>/dev/null

# 2. コピーする（許可リストは、既にあれば上書きしない）
mkdir -p ~/.kiro/steering ~/.kiro/hooks ~/.kiro/readability
cp kiro/steering/readability.md ~/.kiro/steering/
cp kiro/hooks/readability.py kiro/hooks/readability.json ~/.kiro/hooks/
cp -n kiro/readability/allow.txt ~/.kiro/readability/

# 3. 検査スクリプトを確かめる（before は指摘が出る。after は「高 0、中 0」になる）
python3 ~/.kiro/hooks/readability.py lint samples/before.md
python3 ~/.kiro/hooks/readability.py lint samples/after.md
```

4. 新しいセッションを開き、`/hooks` で readability で始まる3つのフックが表示されることを確かめます。
5. エージェントに AI 調の短い Markdown を書かせ、応答の終わりに推敲のターンが1回入ることを確かめます。

Claude Code への導入は、`guide.html` の付録Aを見てください。Kiro Web（クラウドセッション）で使う場合は、付録Bを見てください。

## 止め方と戻し方

- フックだけを止める: `~/.kiro/hooks/readability.json` の `enabled` を `false` にする。
- すべてを外す: コピーした4つのファイルと、`~/.kiro/readability/` を消す。

## 分かっていることと、まだ分からないこと

- 論文が示したのは、AI の文に、読解の負荷と結びつく特徴が多く含まれることまでです。
- 論文は、人に読ませる実験を行っていません。英語だけを分析しています。
- このハーネスで読みやすくなるかどうかは、まだ測られていません。導入した会社ごとに、`evaluation/reading-test.md` の手順で確かめてください。

## 出典とライセンス

- Thomas Hikaru Clark, Matias B. Martin, Kyle Mahowald. "Why is AI-generated language so hard to understand?" arXiv:2610.29162, 2026. https://arxiv.org/abs/2610.29162
- 論文のライセンスは CC BY 4.0 です（https://creativecommons.org/licenses/by/4.0/ ）。キットの要約は論文の内容を日本語でまとめ直したもので、原文から変更しています。英語の例文は論文から引用しました。
- 日本語の閾値は、文化審議会「公用文作成の考え方」（2022年1月7日建議）を参考にしました。
- このキットは MIT License で公開しています（`LICENSE` を参照）。ただし、論文から引用した英語の例文は、元の CC BY 4.0 の条件に従います（`NOTICE` を参照）。
