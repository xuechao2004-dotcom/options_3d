"""
注册 Windows 计划任务：每个交易日 09:00 自动启动 options_bridge
重启后自动生效（开机也能启动，start.bat 内部会检查 bridge 是否已在跑）

用法: python _setup_task_scheduler.py
"""
import subprocess, os, sys

BASE = os.path.dirname(os.path.abspath(__file__))
START_BAT = os.path.join(BASE, "start.bat")
TASK_NAME = "Options3D_Bridge_AutoStart"

def run(cmd):
    print(f"  > {cmd}")
    r = subprocess.run(cmd, capture_output=True, text=True, shell=True)
    if r.stdout: print(f"    {r.stdout.strip()}")
    if r.stderr: print(f"    ERR: {r.stderr.strip()}")
    return r.returncode == 0

def main():
    print(f"=== 注册 Windows 计划任务 ===")
    print(f"任务: {TASK_NAME}")
    print(f"动作: 启动 {START_BAT}")
    print(f"触发: 每个交易日 09:00")
    print()

    # 先删旧任务（如果存在）
    run(f'schtasks /Delete /TN "{TASK_NAME}" /F 2>$null')

    # 用 schtasks 注册 —— 交易日（周一到周五）09:00 启动
    cmd = (
        f'schtasks /Create /TN "{TASK_NAME}" /TR "\"{START_BAT}\"" '
        f'/SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 09:00 '
        f'/RL HIGHEST /F'
    )
    ok = run(cmd)

    if ok:
        print("\n✅ 计划任务注册成功！")
        print(f"\n查看: schtasks /Query /TN \"{TASK_NAME}\" /V /FO LIST")
        print(f"立即手动启动: schtasks /Run /TN \"{TASK_NAME}\"")
        print(f"删除: schtasks /Delete /TN \"{TASK_NAME}\" /F")
    else:
        print("\n❌ 注册失败 — 可能需要管理员权限")
        print("请用右键「以管理员身份运行」CMD 再执行：")
        print(f"  schtasks /Create /TN \"{TASK_NAME}\" /TR \"{START_BAT}\" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 09:00 /RL HIGHEST /F")

if __name__ == "__main__":
    main()
