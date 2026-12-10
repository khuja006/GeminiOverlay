import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys

from PIL import Image, ImageDraw

APP_NAME = "GeminiOverlay"
PROJECT_DIR = Path(__file__).resolve().parent
ICON_PATH = PROJECT_DIR / "app_icon.ico"


def generate_app_icon(path: Path) -> None:
    """Qora va oltin rangli ✦ dastur ikonkasini (.ico) yaratadi."""
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # To'q fon doirasi va oltin hoshiya
    margin = 10
    draw.ellipse(
        (margin, margin, size - margin, size - margin),
        fill=(14, 14, 20, 255),
        outline=(212, 175, 55, 255),
        width=12,
    )

    # Markazda oltin 4 qirrali yulduzcha (✦)
    cx, cy = size // 2, size // 2
    outer = 74
    inner = 22
    star_points = [
        (cx, cy - outer),
        (cx + inner, cy - inner),
        (cx + outer, cy),
        (cx + inner, cy + inner),
        (cx, cy + outer),
        (cx - inner, cy + inner),
        (cx - outer, cy),
        (cx - inner, cy - inner),
    ]
    draw.polygon(star_points, fill=(212, 175, 55, 255))

    img.save(
        path,
        format="ICO",
        sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
    )
    print(f"[OK] Ikonka yaratildi: {path.name}")


def create_windows_shortcut(target_exe: Path, shortcut_path: Path, icon_path: Path) -> None:
    """Windows .lnk yorlig'ini PowerShell WScript.Shell orqali yaratadi."""
    t_exe = str(target_exe).replace("'", "''")
    s_path = str(shortcut_path).replace("'", "''")
    w_dir = str(target_exe.parent).replace("'", "''")
    i_path = str(icon_path).replace("'", "''")

    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{s_path}'); "
        f"$sc.TargetPath = '{t_exe}'; "
        f"$sc.WorkingDirectory = '{w_dir}'; "
        f"$sc.IconLocation = '{i_path}'; "
        "$sc.Save();"
    )
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", ps_script],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def build() -> None:
    if importlib.util.find_spec("PyInstaller") is None:
        print("[XATO] PyInstaller o'rnatilmagan. Avval terminalda bajaring:")
        print("       pip install pyinstaller")
        sys.exit(1)

    generate_app_icon(ICON_PATH)

    # Eski build/dist qoldiqlarini tozalash
    for folder in (PROJECT_DIR / "build", PROJECT_DIR / "dist"):
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=True)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--noconsole",
        "--onedir",
        f"--name={APP_NAME}",
        f"--icon={ICON_PATH}",
        "--collect-all=customtkinter",
        "--collect-all=playwright",
        "--collect-all=sounddevice",
        "--hidden-import=PIL._tkinter_finder",
        "--hidden-import=keyboard",
        "--hidden-import=pyperclip",
        "--hidden-import=mss",
        "--hidden-import=agent_manager",
        "--hidden-import=brain_router",
        "--exclude-module=google.genai",
        "--exclude-module=pytest",
        str(PROJECT_DIR / "main.py"),
    ]

    if importlib.util.find_spec("_sounddevice_data") is not None:
        cmd.insert(-1, "--collect-all=_sounddevice_data")

    print("\n[*] GeminiOverlay.exe yig'ilmoqda (1–2 daqiqa ketishi mumkin)...\n")
    subprocess.run(cmd, cwd=PROJECT_DIR, check=True)

    exe_path = PROJECT_DIR / "dist" / APP_NAME / f"{APP_NAME}.exe"
    if not exe_path.exists():
        print("[XATO] .exe fayli topilmadi.")
        sys.exit(1)

    print(f"\n[MUVAFFAQIYAT] Tayyor ilova: {exe_path}")

    # 1. Desktop yorlig'ini yaratish
    desktop_lnk = Path.home() / "Desktop" / f"{APP_NAME}.lnk"
    try:
        create_windows_shortcut(exe_path, desktop_lnk, ICON_PATH)
        print(f"[OK] Ish stoliga yorliq qo'shildi: {desktop_lnk}")
    except Exception as e:
        print(f"[OGOHLANTIRISH] Desktop yorlig'ini yaratib bo'lmadi: {e}")

    # 2. Windows avto-ishga tushish (Startup)
    ans = input("\nKompyuter yonganda avtomatik ishga tushsinmi? (y/n): ").strip().lower()
    startup_dir = (
        Path.home()
        / "AppData"
        / "Roaming"
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
    )
    startup_lnk = startup_dir / f"{APP_NAME}.lnk"

    if ans in ("y", "ha", "yes", "1"):
        try:
            startup_dir.mkdir(parents=True, exist_ok=True)
            create_windows_shortcut(exe_path, startup_lnk, ICON_PATH)
            print(f"[OK] Windows avto-ishga tushish yoqildi: {startup_lnk}")
        except Exception as e:
            print(f"[OGOHLANTIRISH] Startup yorlig'ini yaratib bo'lmadi: {e}")
    elif startup_lnk.exists():
        try:
            startup_lnk.unlink()
            print("[OK] Eski Startup yorlig'i o'chirildi.")
        except Exception:
            pass

    print("\nYakunlandi! Endi VS Code va terminalni yopib, GeminiOverlay.exe ni ishga tushirishingiz mumkin.")


if __name__ == "__main__":
    build()