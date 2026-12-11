"""Interactive, opt-in setup for this folder's Windows recovery task."""
from __future__ import annotations

import datetime as dt
from pathlib import Path
import sys
import traceback

ROOT = Path(__file__).resolve().parent
# The BAT uses isolated Python; imports belong to this extracted installation.
sys.path.insert(0, str(ROOT))
GUIDANCE = ("먼저 실행_Windows.bat를 열어 뉴스 종류·주제·모델 설정을 마치고, "
            "홈 화면에서 사용할 보관함의 예약을 켜세요.")


def show_plan(proposal):
    print("\n이 폴더의 Windows 자동 복구 계획")
    print("프로그램 폴더: " + proposal["manager_root"])
    print("Windows 작업 이름: " + proposal["task_name"])
    print("현재 Windows 사용자: " + proposal["sid"])
    print("등록할 Python 실행 파일: " + proposal["pythonw"])
    trigger_ids = {item["id"] for item in proposal["calendar"]["triggers"]}
    from news_manager.registry import Registry
    for record in Registry(Path(proposal["manager_root"]), ROOT).records():
        spec = record.get("schedule", {})
        days = [day for day in spec.get("weekdays", [])
                if f"recovery_{record['id']}_{day}" in trigger_ids]
        if days:
            names = "·".join("월화수목금토일"[day] for day in days)
            print(f"홈 예약: {record.get('name', record['id'])} / {names} "
                  f"{spec['hour']:02d}:{spec['minute']:02d} / {spec['timezone']}")
    for item in proposal["calendar"]["triggers"]:
        print("다음 확인 시작 (PC 시간): " + item["start_boundary"])
    print("홈 예약 시각부터 5분 간격으로 확인하며, 당일 복구 1회 또는 회차 종료 후 확인을 마칩니다.")
    print("Windows 로그인 중에만 일반 사용자 권한으로 실행합니다. 비밀번호를 저장하지 않습니다.")
    print("PC를 깨우거나 전원·절전·방화벽·보안 설정을 바꾸지 않습니다.")
    print("PC 전원, Windows 로그인, 인터넷 및 Claude Code 로그인이 필요합니다.")


def show_status(proposal, status):
    print("\nWindows 작업 이름: " + proposal["task_name"])
    if not status.get("registered"):
        print("실제 Windows 작업: 등록되어 있지 않습니다.")
        return
    print("실제 Windows 작업: 등록됨 / 이 폴더·현재 사용자 소유: "
          + ("확인" if status.get("owned") else "확인되지 않음"))
    for key, label in (("enabled", "사용 여부"), ("state", "Windows 상태 코드"),
                       ("last_result", "최근 결과 코드"), ("last_run", "최근 실행"),
                       ("next_run", "다음 실행"), ("runtime_exists", "Python 실행 파일 존재")):
        if key in status:
            print(f"{label}: {status[key]}")


def operate(choice, root):
    import manager_recovery as recovery
    # An untouched starter must not prompt for a Windows change or create state.
    if choice == "1":
        config = recovery.read(root / "config.json", {})
        registry = recovery.read(root / "manager_data/libraries.json", {})
        if (config.get("manager", {}).get("enabled") is not True
                or not registry.get("libraries")):
            print(GUIDANCE)
            return
        if not recovery.recovery_schedule.plan(root)["triggers"]:
            print("자동 복구에 사용할 활성 홈 예약이 없습니다. " + GUIDANCE)
            return
    sid = recovery.powershell({"mode": "identity"})["sid"]
    proposal = recovery.existing_plan(root, sid)
    current = recovery.task_status(proposal)
    if choice == "2":
        show_status(proposal, current)
        return
    if choice == "1":
        if current.get("registered"):
            show_status(proposal, current)
            print("같은 이름의 작업이 이미 있어 덮어쓰거나 변경하지 않았습니다.")
            return
        # A stale control may refer to a removed Python installation. Inspect it
        # above, but every new task must use the verified current interpreter.
        proposal = recovery.plan(root, sid)
        show_plan(proposal)
        if not proposal["calendar"]["triggers"]:
            print(GUIDANCE)
            return
        if input("이 계획대로 Windows 작업을 등록할까요? Y를 입력해야 등록합니다: ").strip().upper() != "Y":
            print("등록을 취소했습니다.")
            return
        latest = recovery.plan(root, sid)
        if latest["xml"] != proposal["xml"]:
            raise RuntimeError("확인 중 홈 예약 또는 실행 설정이 바뀌었습니다. 다시 실행해 계획을 확인하세요.")
        result = recovery.install(proposal)
        print("자동 복구 작업을 등록하고 실제 상태를 확인했습니다.")
        show_status(proposal, result)
        return
    show_status(proposal, current)
    if not current.get("registered"):
        return
    if not current.get("owned"):
        raise RuntimeError("이 폴더와 현재 사용자 소유로 확인되지 않아 작업을 제거하지 않았습니다.")
    print("위 자동 복구 작업만 제거합니다. 실행 중인 뉴스 관리자는 중지하지 않습니다.")
    if input("제거하려면 Y를 입력하세요: ").strip().upper() != "Y":
        print("제거를 취소했습니다.")
        return
    result = recovery.remove(proposal)
    print("자동 복구 작업을 제거했습니다." if result.get("removed") else result["message"])


def main() -> int:
    log_path = ROOT / "logs" / ("recovery-setup-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".log")
    result = 0
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8", buffering=1) as log:
            try:
                print("선택적 Windows 자동 복구 설정\n1. 등록 계획 확인 및 등록\n2. 실제 상태 확인\n3. 이 작업 제거\n0. 종료")
                choice = input("번호를 입력하세요: ").strip()
                if choice in {"1", "2", "3"}:
                    operate(choice, ROOT)
                elif choice != "0":
                    print("0~3 중 하나를 선택하세요. 설정을 변경하지 않았습니다.")
            except (EOFError, KeyboardInterrupt):
                print("\n입력이 종료되었습니다. 추가 작업을 진행하지 않습니다.")
            except Exception as error:
                traceback.print_exc(file=log)
                print("설정 오류: " + str(error), file=sys.stderr)
                print("오류 기록: " + str(log_path), file=sys.stderr)
                result = 1
    except OSError as error:
        print("설정 기록을 저장할 수 없습니다: " + str(error), file=sys.stderr)
        print("프로그램 폴더의 쓰기 권한을 확인하세요.", file=sys.stderr)
        result = 1
    finally:
        try:
            input("\n내용을 확인한 뒤 Enter를 누르면 이 창을 닫습니다: ")
        except (EOFError, KeyboardInterrupt):
            pass
    return result


if __name__ == "__main__":
    raise SystemExit(main())
