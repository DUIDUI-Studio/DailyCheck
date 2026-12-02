# 版本锚点（W2-261202-F44EE354）

以工作树实取为准：

```bash
git rev-parse HEAD
git rev-parse HEAD^{tree}
git rev-parse 411ebcf398557b8cd3a6f7623fcf84fe458d9f44
```

提交后由协调者回填完整 40 位 H 与 tree。打包时若文档自指差一，以 `git rev-parse` 为准。

| 锚点 | 说明 |
| --- | --- |
| B | `411ebcf398557b8cd3a6f7623fcf84fe458d9f44` |
| 源 P1 合成 H | `822fc8e7e13095786cd82eddd3552b1eac3a072b` |
| 本单候选 H | （提交后填写） |
| 本单 tree | （提交后填写） |
