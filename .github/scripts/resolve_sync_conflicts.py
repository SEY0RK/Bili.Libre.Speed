#!/usr/bin/env python3
"""合并上游 Canary 后，自动解决已知的冲突。

规则来源：2026-11-28 制定的同步方案（见工作区 plan/merge-upstream-20261128.md）。

设计原则：
1. **先断言再动手** —— 每个文件的冲突块数量、每处补丁的锚点数量都要先校验，
   对不上就报错退出，绝不猜测性地改代码。
2. **幂等** —— 重复执行结果一致；已经处理过的文件再次执行不会二次修改。
3. 只处理已知的 7 个冲突文件，其余交给 git 自动合并。
"""

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# diff3 风格：<<<<<<< 自己 / ||||||| 基准 / ======= / 对方 / >>>>>>>
DIFF3 = re.compile(
    r'<<<<<<< [^\n]*\n(?P<ours>.*?)'
    r'\|\|\|\|\|\|\| [^\n]*\n(?P<base>.*?)'
    r'=======\n(?P<theirs>.*?)'
    r'>>>>>>> [^\n]*\n',
    re.S,
)
# 默认 merge 风格：没有基准段。GitHub Actions 上的 git 就是这种。
PLAIN = re.compile(
    r'<<<<<<< [^\n]*\n(?P<ours>.*?)'
    r'=======\n(?P<theirs>.*?)'
    r'>>>>>>> [^\n]*\n',
    re.S,
)

# 每个文件期望的冲突块数。数量不符说明上游又改了别的地方，必须人工重看。
EXPECTED_BLOCKS = {
    'lib/pages/mine/view.dart': 4,
    'lib/pages/setting/models/style_settings.dart': 5,
    'lib/pages/video/view.dart': 2,
    'lib/grpc/reply.dart': 1,
    'lib/plugin/pl_player/controller.dart': 1,
    'lib/utils/storage_key.dart': 1,
    'lib/utils/storage_pref.dart': 1,
}

# 冲突块的处理策略：
#   theirs —— 整块用上游
#   ours   —— 整块用自己的
#   both   —— 两边内容都保留（自己在前）
#   pl     —— 播放器参数：自己的 video-sync + 上游的网络重连参数
STRATEGY = {
    'lib/pages/mine/view.dart': 'theirs',
    'lib/pages/setting/models/style_settings.dart': 'theirs',
    'lib/pages/video/view.dart': 'ours',
    'lib/grpc/reply.dart': 'ours',
    'lib/utils/storage_key.dart': 'theirs',
    'lib/utils/storage_pref.dart': 'theirs',
    'lib/plugin/pl_player/controller.dart': 'pl',
    # 上游只在这个文件里改了一行（isUgc && !isFileSource），
    # 取自己的版本后由下面的补丁把那一行补回来。
    'lib/pages/video/reply/controller.dart': 'ours',
}

# 播放器那一块合并后的内容（自己保留 baseline 判断，上游加网络重连）
PL_MERGED = (
    "'video-sync': baseline ? 'display-resample' : Pref.videoSync,\n"
    "'network-timeout': '15',\n"
    "'stream-lavf-o':\n"
    "    'reconnect=1,reconnect_streamed=1,reconnect_on_network_error=1,reconnect_delay_max=30',\n"
)


def read(path: Path):
    """读文件，把 CRLF 归一成 LF，同时记下原本是不是 CRLF。"""
    raw = path.read_bytes()
    return raw.decode('utf-8').replace('\r\n', '\n'), b'\r\n' in raw


def write(path: Path, text: str, crlf: bool):
    """写回文件，保持原来的换行符风格，避免整文件 diff。"""
    if crlf:
        text = text.replace('\r\n', '\n').replace('\n', '\r\n')
    path.write_bytes(text.encode('utf-8'))


def conflicted_files():
    """问 git 要当前真正还没解掉的文件清单。"""
    out = subprocess.run(
        ['git', 'diff', '--name-only', '--diff-filter=U'],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        raise SystemExit('✗ 无法获取冲突文件清单：' + out.stderr.strip())
    return [x for x in out.stdout.split('\n') if x.strip()]


def resolve_conflicts(path: Path, strategy: str) -> int:
    """把文件里的冲突标记按策略换掉，返回处理的块数。"""
    text, crlf = read(path)

    if '<<<<<<< ' not in text:
        print(f'  [{path}] 没有冲突标记，跳过')
        return 0

    pattern = DIFF3 if '|||||||' in text else PLAIN
    found = 0
    out, pos = [], 0
    for m in pattern.finditer(text):
        out.append(text[pos:m.start()])
        ours, theirs = m.group('ours'), m.group('theirs')
        if strategy == 'theirs':
            out.append(theirs)
        elif strategy == 'ours':
            out.append(ours)
        elif strategy == 'both':
            out.append(ours + theirs)
        elif strategy == 'pl':
            out.append(PL_MERGED)
        else:
            raise ValueError(f'未知策略 {strategy}')
        found += 1
        pos = m.end()
    out.append(text[pos:])

    expect = EXPECTED_BLOCKS.get(str(path.relative_to(ROOT)))
    if expect is not None and found != expect:
        raise SystemExit(
            f'✗ {path} 冲突块数 {found}，预期 {expect}。'
            f'上游可能改了新位置，需要人工重看。'
        )

    write(path, ''.join(out), crlf)
    print(f'  ✓ {path} 解决 {found} 块（策略 {strategy}）')
    return found


def patch(path: Path, replacements, label: str):
    """定点替换：每处锚点必须唯一命中，否则整体失败。"""
    if not path.exists():
        raise SystemExit(f'✗ 文件不存在：{path}')

    text, crlf = read(path)
    changed = False
    for item in replacements:
        old, new, note = item[0], item[1], item[2]
        # add 模式：新内容可能包含原文，只能靠"结果是否已在"判断幂等
        # replace 模式：原文消失即算已处理
        mode = item[3] if len(item) > 3 else 'replace'
        applied = (new in text) if mode == 'add' else (old not in text)
        if applied:
            print(f'  - {label}/{note} 已应用，跳过')
            continue
        count = text.count(old)
        if count != 1:
            raise SystemExit(f'✗ {label}/{note} 锚点命中 {count} 次（应为 1）')
        text = text.replace(old, new)
        changed = True
        print(f'  ✓ {label}/{note}')

    if changed:
        write(path, text, crlf)


def report_unknown(path: Path):
    """把策略表以外的冲突原样打出来，交给人工判断。"""
    text, _ = read(path)
    pattern = DIFF3 if '|||||||' in text else PLAIN
    print(f'\n===== 未预期的冲突：{path.relative_to(ROOT)} =====')
    for i, m in enumerate(pattern.finditer(text), 1):
        print(f'--- 第 {i} 块 ---')
        print('【我方】')
        print(m.group('ours')[:1200])
        print('【上游】')
        print(m.group('theirs')[:1200])
    print('===== 以上需要人工定策略 =====\n')


def main():
    # ---------- 0. 先看 git 认为哪些文件没解掉 ----------
    pending = conflicted_files()
    print('git 报告的冲突文件：')
    for f in pending:
        print('  ' + f)
    if not pending:
        print('（没有冲突）')

    unknown = [f for f in pending if f not in STRATEGY]
    if unknown:
        for f in unknown:
            p = ROOT / f
            if p.exists():
                report_unknown(p)
        raise SystemExit(
            '✗ 上列文件不在自动解决策略内，请人工确认后补进 STRATEGY。'
        )

    # ---------- 1. 解冲突 ----------
    print('\n== 解决冲突 ==')
    for rel, strategy in STRATEGY.items():
        path = ROOT / rel
        if not path.exists():
            raise SystemExit(f'✗ 文件不存在：{path}')
        resolve_conflicts(path, strategy)

    # ---------- 2. 存储键：上游删了 mineBtn* 系列，但要留住 foldDepth ----------
    print('\n== 存储键补 foldDepth ==')
    patch(
        ROOT / 'lib/utils/storage_key.dart',
        [
            (
                "      mineButtons = 'mineButtons',",
                "      mineButtons = 'mineButtons',\n"
                "      foldDepth = 'foldDepth',",
                '补回 foldDepth 常量',
                'add',
            ),
        ],
        'storage_key.dart',
    )

    # ---------- 3. 快捷按钮：把「倍速设置」「网关管理」纳入可调 ----------
    print('== 快捷按钮纳入枚举 ==')
    patch(
        ROOT / 'lib/models/common/mine_button_type.dart',
        [
            (
                "  playbackStats('播放统计');",
                "  playbackStats('播放统计'),\n"
                "\n"
                "  // 本地补充：上游把这两项钉死在页面上、不参与配置，这里纳入可调\n"
                "  speed('倍速设置'),\n"
                "  gateway('网关管理');",
                '枚举补两项',
            ),
            (
                "  static const List<MineButtonType> kDefault = [\n"
                "    .history,\n"
                "    .oneKeyListen,\n"
                "    .later,\n"
                "    .avSettings,\n"
                "    .networkPolicy,\n"
                "    .orientation,\n"
                "    .creator,\n"
                "    .download,\n"
                "    .audioSettings,\n"
                "    .playbackStats,\n"
                "  ];",
                "  static const List<MineButtonType> kDefault = [\n"
                "    .oneKeyListen,\n"
                "    .speed,\n"
                "    .history,\n"
                "    .sub,\n"
                "    .later,\n"
                "    .avSettings,\n"
                "    .networkPolicy,\n"
                "    .orientation,\n"
                "    .creator,\n"
                "    .download,\n"
                "    .gateway,\n"
                "    .audioSettings,\n"
                "    .playbackStats,\n"
                "  ];",
                '默认顺序补两项',
            ),
        ],
        'mine_button_type.dart',
    )

    patch(
        ROOT / 'lib/pages/mine/view.dart',
        [
            (
                "      _actionButton(\n"
                "        icon: Icon(Icons.speed_outlined, color: primary),\n"
                "        title: '倍速设置',\n"
                "        onTap: () => Get.toNamed('/playSpeedSet'),\n"
                "      ),\n"
                "      for (final type in Pref.mineButtons)",
                "      for (final type in Pref.mineButtons)",
                '去掉硬编码的倍速按钮',
            ),
            (
                "        },\n"
                "      _actionButton(\n"
                "        icon: Icon(MdiIcons.routerNetwork, color: primary),\n"
                "        title: '网关管理',\n"
                "        onTap: () => Get.to(() => const BroTechPage()),\n"
                "      ),\n"
                "    ];",
                "        },\n"
                "    ];",
                '去掉硬编码的网关按钮',
            ),
            (
                "    .playbackStats => Icon(Icons.insights_outlined, color: color),\n"
                "  };",
                "    .playbackStats => Icon(Icons.insights_outlined, color: color),\n"
                "    .speed => Icon(Icons.speed_outlined, color: color),\n"
                "    .gateway => Icon(MdiIcons.routerNetwork, color: color),\n"
                "  };",
                '补两个图标',
            ),
            (
                "      case .playbackStats:\n"
                "        Get.toNamed('/playbackStats');\n"
                "    }",
                "      case .playbackStats:\n"
                "        Get.toNamed('/playbackStats');\n"
                "      case .speed:\n"
                "        Get.toNamed('/playSpeedSet');\n"
                "      case .gateway:\n"
                "        Get.to(() => const BroTechPage());\n"
                "    }",
                '补两个点击行为',
            ),
        ],
        'mine/view.dart',
    )

    # ---------- 3. 补回上游对评论控制器的单行改动 ----------
    patch(
        ROOT / 'lib/pages/video/reply/controller.dart',
        [
            (
                'if (videoCtr.isUgc) {',
                'if (videoCtr.isUgc && !videoCtr.isFileSource) {',
                '补回上游的本地文件判断',
            ),
        ],
        'video/reply/controller.dart',
    )

    # ---------- 4. 改完顺序立刻生效（本地的老功能，接到上游新骨架上） ----------
    print('== 接回「改完立刻生效」 ==')
    patch(
        ROOT / 'lib/utils/storage_pref.dart',
        [
            (
                "  static List<MineButtonType> get mineButtons =>\n"
                "      (_setting.get(SettingBoxKey.mineButtons) as List?)\n"
                "          ?.map<MineButtonType>((index) => .values[index])\n"
                "          .toList() ??\n"
                "      MineButtonType.kDefault;",
                "  static List<MineButtonType> get mineButtons =>\n"
                "      (_setting.get(SettingBoxKey.mineButtons) as List?)\n"
                "          ?.map<MineButtonType>((index) => .values[index])\n"
                "          .toList() ??\n"
                "      MineButtonType.kDefault;\n"
                "\n"
                "  /// 快捷按钮配置改动后 +1；我的页监听它，改完立刻重排，不必重进页面。\n"
                "  static final RxInt mineButtonsRev = 0.obs;\n"
                "\n"
                "  /// 楼中楼的自动折叠层数；0 表示不折叠。\n"
                "  /// 上游把这处的删除带进来了，但评论设置页与楼中楼控制器仍在读，必须保留。\n"
                "  static int get foldDepth =>\n"
                "      _setting.get(SettingBoxKey.foldDepth, defaultValue: 0);",
                '加刷新信号与折叠层级',
                'add',
            ),
        ],
        'storage_pref.dart',
    )

    patch(
        ROOT / 'lib/pages/setting/models/style_settings.dart',
        [
            (
                "import 'package:PiliBro/pages/setting/widgets/mine_buttons_dialog.dart';\n",
                '',
                '移除已删除组件的导入',
            ),
            (
                "    await GStorage.setting.put(\n"
                "      SettingBoxKey.mineButtons,\n"
                "      res.map((item) => item.index).toList(),\n"
                "    );\n"
                "    setState();",
                "    await GStorage.setting.put(\n"
                "      SettingBoxKey.mineButtons,\n"
                "      res.map((item) => item.index).toList(),\n"
                "    );\n"
                "    Pref.mineButtonsRev.value++;\n"
                "    setState();",
                '存完发信号',
            ),
        ],
        'style_settings.dart',
    )

    patch(
        ROOT / 'lib/pages/mine/view.dart',
        [
            (
                'MineAction.revision.value;',
                'Pref.mineButtonsRev.value;',
                '我的页监听信号',
            ),
        ],
        'mine/view.dart',
    )

    # 上一处若本来就已换成 Pref.mineButtonsRev，MineAction 引用应已清零
    mine_view = (ROOT / 'lib/pages/mine/view.dart').read_bytes().decode('utf-8')
    if 'MineAction' in mine_view:
        raise SystemExit('✗ lib/pages/mine/view.dart 里仍有 MineAction 残留')

    print('\n全部处理完成。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
