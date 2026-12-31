# 四款 H5 游戏

[返回游造首页](../README.md) · [单独部署](#单独部署) · [校验 ZIP](#核对原件) · [查看实测记录](../验收记录.md#交付包独立复跑)

选一款游戏，点击标题中的 ZIP 链接进入文件页，选择 **Download raw file** 下载。每个包都是独立的静态站点，解压后用浏览器试玩，无需搭建工作台、连接数据库或配置模型。

## 选一款试玩

| [流浪猫收容所 v5 · ZIP](流浪猫收容所-v5.zip) | [黑洞吞噬 v5 · ZIP](黑洞吞噬-v5.zip) |
| :--- | :--- |
| ![一只猫咪已回到红心窝，巡逻犬停在场地中央](../docs/images/games/shelter/mouse-play.jpg) | ![黑洞穿过城市街道，车辆被卷起后向两侧喷射](../docs/images/games/black-hole/mouse-play.jpg) |
| **安置 6 只猫。** 按住猫咪约 0.55 秒，等它平静后绕过巡逻范围，拖到图案匹配的窝里松手。触屏时也能用另一根手指点「安抚」。 | **让黑洞沿街吞噬物体。** 按住拖动，松手喷射，尽量摧毁更多建筑。开局前可点右上角切换视角。浏览器需支持 WebGL 2。 |
| [触屏画面](../docs/images/games/shelter/touch-play.jpg) · [全部安置](../docs/images/games/shelter/touch-finish.jpg) | [触屏画面](../docs/images/games/black-hole/touch-play.jpg) · [破坏率结算](../docs/images/games/black-hole/touch-finish.jpg) |

| [钟表匠的烦恼 v3 · ZIP](钟表匠的烦恼-v3.zip) | [游乐场打气球 v7 · ZIP](游乐场打气球-v7.zip) |
| :--- | :--- |
| ![怀表里的发光轴提示下一枚齿轮应放在哪里](../docs/images/games/clockwork/mouse-play.jpg) | ![飞镖命中一只气球后得分，场上还有需要避开的黑色骷髅气球](../docs/images/games/balloons/mouse-play.jpg) |
| **装好 3 枚齿轮，再上弦两圈。** 从镊子槽拖出齿轮，等青绿刻线闭合时对准发光轴松手。按住钥匙蓝点顺时针旋转，可以分段完成。 | **20 镖内命中 12 次。** 按住飞镖向后拉，参考预测落点调整方向和力度，松手投掷。避开骷髅炸弹，留意剩余生命值。 |
| [触屏画面](../docs/images/games/clockwork/touch-play.jpg) · [修复完成](../docs/images/games/clockwork/touch-finish.jpg) | [触屏画面](../docs/images/games/balloons/touch-play.jpg) · [挑战结算](../docs/images/games/balloons/touch-finish.jpg) |

四幅横屏画面来自 1366×768 鼠标测试。触屏和结算链接对应 412×915 视口，均在解压后的独立站点截取。

## 单独部署

1. 选一款，解压到一个新目录。保留根目录的 `index.html`、`game.js`、`game.css` 以及 `assets` 的相对位置。《黑洞吞噬》还需保留 `three-license.txt`。
2. 使用 HTTP 或 HTTPS 提供该目录。仅在自己电脑试玩且已安装 Python 时，可以在**解压后的游戏目录**打开终端，运行下方命令。不要用项目根目录或后端目录作为静态站点。
3. 在浏览器打开 [本机入口](http://127.0.0.1:8080/)，结束试玩后在终端按 Ctrl+C。多个游戏部署时给每款独立目录，避免同名脚本互相覆盖。

~~~powershell
python -m http.server 8080 --bind 127.0.0.1
~~~

如果已在本机启动游造并保留对应的交付数据，也可打开[成品库](http://127.0.0.1:8175/#/releases)直接试玩。

## 核对原件

[SHA256SUMS.txt](SHA256SUMS.txt) 按文件名记录浏览器下载的字节摘要。若只下载一款，请将下例中的文件名换成实际的 ZIP 名称，单独比对清单中的那一行。

~~~powershell
Get-FileHash -LiteralPath .\流浪猫收容所-v5.zip -Algorithm SHA256
~~~

下载全部四个 ZIP 和清单后，在同一目录运行下面的 PowerShell 命令。任一文件缺失或被修改时会报错。

~~~powershell
Get-Content -LiteralPath .\SHA256SUMS.txt -Encoding utf8 | ForEach-Object {
    $digest, $name = $_ -split '  ', 2
    if ((Get-FileHash -LiteralPath $name -Algorithm SHA256 -ErrorAction Stop).Hash -ne $digest) {
        throw "校验失败 $name"
    }
    Write-Output "通过 $name"
}
~~~

交付包均经过 Chromium 触摸和鼠标测试。真机表现取决于浏览器和硬件。工作台内的后续修改会生成新的版本，此处保留本次验收的原件。
