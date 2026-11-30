# 卡牌 IR 说明

IR 是 `py/lift.py` 从语法树提升出来的 JSON，一张牌一个对象。目标是「够小、能执行」：只保留战斗语义，表现调用全部丢掉并单独记账。样例见 `samples/*.ir.json`。

## 顶层

| 字段 | 内容 |
|---|---|
| `id` | 类名，与 `CardId` 枚举同名 |
| `pool` | 所在牌池（取自 `CardPools` 里的 `GenerateAllCards`） |
| `meta` | 构造函数 `base(费用, 类型, 稀有度, 目标)` 与属性 `HasEnergyCostX`、`CanonicalStarCost`、`MaxUpgradeLevel`、`CanonicalKeywords`、`CanonicalTags` |
| `vars` | `CanonicalVars`：`{name, kind, base, props?, power?, mult?}`。`name` 按游戏规则定（带名字的构造参数 > `PowerVar<T>` 取 `T` > 类名去掉 `Var`）；计算变量的乘数 lambda 提升成表达式放在 `mult` |
| `upgrade` | `OnUpgrade`：`{op: var, name, delta}`、`{op: cost, delta}`、`{op: keyword_add/keyword_remove, kw}` |
| `on_play` | `OnPlay` 的语句序列（下节） |
| `other_methods` | 牌自己重写的其它方法名（本小样不提升） |
| `issues` | 提升失败的构造：`{where, cat, detail, line}`。为空即「结构完整」 |
| `vocab` | 用到的游戏 API 与状态读取键（`api:类型.方法`、`read:类型.属性`、`linq:…`、`rng:…`、`state:…`），与 `api_map.tsv` 的键一致 |
| `ignored` | 丢掉的表现调用 |

## 语句（`s` 字段）

| `s` | 字段 | 来源 |
|---|---|---|
| `require_target` | `e` | `ArgumentNullException.ThrowIfNull(cardPlay.Target)` |
| `attack` | `dmg`、`hits`、`target`（`single`/`all`/`random`）、`src`、`bind?`、`before_damage?` | `DamageCmd.Attack(..)` 流式链；表现方法（`WithHitFx` 等）丢掉；分步构建（先 `let`、后 `Execute`）合并成一条 |
| `do` | `e` | 表达式语句（命令调用） |
| `let` | `n`、`e` | 局部声明 |
| `set` | `lhs`（`local`/`var`/`own_field`/`write`）、`op`、`e` | 赋值、`++`/`--` |
| `if` | `c`、`then`、`else?` | |
| `foreach` | `v`、`coll`、`body` | |
| `repeat` | `v`、`from`、`to`、`body` | 只认 `for (int i = a; i < b; i++)` |
| `while` | `c`、`body`、`do` | `while` / `do…while` |
| `return` / `break` / `continue` | | |
| `unsupported` | `cat`、`detail` | 提升失败的语句占位（同时记进 `issues`） |

## 表达式（按键区分）

- 字面量：`num`（十进制字符串）、`bool`、`str`、`null`、`enum`（`"CardType.Attack"`）
- 上下文：`ctx` ∈ `target`（`cardPlay.Target`）、`owner`（`Owner.Creature`）、`player`（`Owner`）、`self`（`this`）、`combat`、`choice`、`card_play`、`run`、`rng`
- 变量：`var`（`DynamicVars.X.BaseValue`，`int: true` 表示 `IntValue`）、`varref`（整个变量对象，如传给 `GainBlock`）、`calc`（`CalculatedVar.Calculate(target)`）、`varprops`
- `upgraded`（`IsUpgraded`）、`local`、`param`、`static`、`own_field`（牌私有字段）
- 牌堆：`pile`（`PileType.X.GetPile(owner)`）
- 状态读取：`{read: 属性, of: 表达式, on: 推断出的接收者类型}`
- 调用：`{api: "类型.方法", recv?, args: [{name?, e}], targs?}`
- 集合：`{linq: 方法, src, args}`（`Where`/`Count`/`Any`/`FirstOrDefault`…，查询语法 `from…where…select` 也折成 `Where`）、`list`、`list_add`
- 随机：`{rng: NextItem|StableShuffle|TakeRandom, stream?, src?, args}`
- 运算：`bin`、`not`、`neg`、`cond`、`cast`、`istype`
- `lambda`：`{lambda: [参数], body}`；只认单表达式体
- `let_in`：内联本类单语句辅助方法时的形参绑定

## 判定

- 结构完整：`issues` 为空，即所有语句和表达式都落在上面这些构造里。
- 词汇完整：`vocab` 的每个键在 `api_map.tsv` 里状态是「一一对应」「需适配」「IR构造」或「表现」。
- 完整提取 = 两者都满足。

## 表现调用（忽略表）

判断依据写在 `lift.py` 开头：接收者或类型是 Godot 节点类（`N` 开头、第二个字母大写，在 `MegaCrit.Sts2.Core.Nodes.*`）；命令类里只做动画/音效/特效/等待/预览的方法（`VfxCmd.*`、`SfxCmd.*`、`Cmd.Wait`、`CreatureCmd.TriggerAnim`、`CardCmd.Preview`、`MelodyCmd.PlayMelodyVfx`）；攻击构造器上只设表现参数的方法；角色类的动画名/延时查询；日志。以下也一并丢掉：`CardCmd.PreviewCardPileAdd(x, …)` 只保留 `x`；初值是表现调用、之后只在表现调用里用到的局部；分支或循环体只剩表现调用的 `if`/`foreach`；条件读到表现局部且分支只有 `return` 的 `if`。表现调用若出现在逻辑表达式里（例如 `if (SaveManager…FastMode)` 决定逻辑），记为失败 `表现调用嵌入逻辑`，不静默丢弃。
