"""The operating system's own folder dialog, shown by the Core on the person's machine.

A browser cannot hand a web page a folder's full path, but the Core runs on the same computer as the
person, so it can ask the system to show its dialog and return the path they chose. On Windows that is
the File Explorer folder picker (the modern IFileOpenDialog in folder mode, the one with the address
bar, Quick access and your drives), shown by a short-lived PowerShell child. Elsewhere, or if that
fails, a tkinter dialog. Both run in a child process so a GUI never blocks the Core. A headless or
remote Core answers that it cannot show a dialog; the person then pastes a path instead. The chosen
path is only a string the person picked: choosing a folder grants nothing, and the folder tools still
decide what may be read.
"""
from __future__ import annotations

import os
import subprocess
import sys

# IFileOpenDialog with FOS_PICKFOLDERS: the vtable order is the Windows SDK's, and must not change.
_WINDOWS_PICKER = r'''
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
[ComImport, Guid("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7")] class FileOpenDialogClass {}
[ComImport, Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IShellItem {
  void BindToHandler(IntPtr pbc, ref Guid bhid, ref Guid riid, out IntPtr ppv);
  void GetParent(out IShellItem ppsi);
  void GetDisplayName(uint sigdnName, [MarshalAs(UnmanagedType.LPWStr)] out string name);
  void GetAttributes(uint mask, out uint attrs);
  void Compare(IShellItem psi, uint hint, out int order);
}
[ComImport, Guid("D57C7288-D4AD-4768-BE02-9D969532D960"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IFileOpenDialog {
  [PreserveSig] int Show(IntPtr parent);
  void SetFileTypes(uint c, IntPtr f); void SetFileTypeIndex(uint i); void GetFileTypeIndex(out uint i);
  void Advise(IntPtr p, out uint c); void Unadvise(uint c);
  void SetOptions(uint o); void GetOptions(out uint o);
  void SetDefaultFolder(IShellItem s); void SetFolder(IShellItem s); void GetFolder(out IShellItem s);
  void GetCurrentSelection(out IShellItem s);
  void SetFileName([MarshalAs(UnmanagedType.LPWStr)] string n); void GetFileName([MarshalAs(UnmanagedType.LPWStr)] out string n);
  void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string t);
  void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string t);
  void SetFileNameLabel([MarshalAs(UnmanagedType.LPWStr)] string t);
  void GetResult(out IShellItem s);
}
public static class FolderPick {
  public static string Choose(string title) {
    var dialog = (IFileOpenDialog)new FileOpenDialogClass();
    uint options; dialog.GetOptions(out options);
    dialog.SetOptions(options | 0x20 | 0x40 | 0x800);   // pick folders, file-system only, the path must exist
    dialog.SetTitle(title);
    if (dialog.Show(IntPtr.Zero) != 0) return "";
    IShellItem item; dialog.GetResult(out item);
    string path; item.GetDisplayName(0x80058000, out path);   // SIGDN_FILESYSPATH
    return path ?? "";
  }
}
"@
if ($env:LIBRARIAN_PICK_DRYRUN) { Write-Output "compiled"; exit 0 }
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Write-Output ([FolderPick]::Choose($env:LIBRARIAN_PICK_TITLE))
'''

_TK_SCRIPT = (
    "import sys, tkinter\n"
    "from tkinter import filedialog\n"
    "root = tkinter.Tk(); root.withdraw(); root.attributes('-topmost', True)\n"
    "sys.stdout.write(filedialog.askdirectory(title=sys.argv[1], mustexist=True) or '')\n"
)


def _run(command: list[str], env: dict[str, str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=env)


def pick_folder(title: str = "Choose a folder", timeout: float = 300.0) -> dict:
    """{'path': '<chosen folder>'}, {'cancelled': True}, or {'unavailable': '<why>'}."""
    title = (title or "Choose a folder")[:120]
    attempts: list[tuple[list[str], dict[str, str]]] = []
    if os.name == "nt":
        attempts.append((["powershell", "-NoProfile", "-NonInteractive", "-STA", "-Command", _WINDOWS_PICKER],
                         {**os.environ, "LIBRARIAN_PICK_TITLE": title}))
    attempts.append(([sys.executable, "-c", _TK_SCRIPT, title], dict(os.environ)))
    reason = "this computer cannot show a folder dialog here; paste the path instead"
    for command, env in attempts:
        try:
            done = _run(command, env, timeout)
        except subprocess.TimeoutExpired:
            return {"cancelled": True}
        except OSError as exc:
            reason = f"the folder dialog could not start: {exc}"
            continue
        if done.returncode != 0:
            continue
        path = done.stdout.strip()
        return {"path": path.replace("\\", "/")} if path else {"cancelled": True}
    return {"unavailable": reason}
