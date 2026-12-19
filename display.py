"""Cardputer terminal view. Run with python3 display.py."""
import curses
import json
import time
import urllib.request


def screen(win):
    win.timeout(250)
    page = 0
    index = 0
    refresh = 0
    data = {}
    while True:
        if time.monotonic() >= refresh:
            try:
                with urllib.request.urlopen("http://127.0.0.1:8777/api/status", timeout=4) as r:
                    data = json.load(r)
            except (OSError, ValueError):
                data = {}
            refresh = time.monotonic() + 4
        win.erase()
        height, width = win.getmaxyx()
        if data:
            ps4 = data["ps4"]
            items = data["packages"] if page == 0 else data["jobs"]
            index = min(index, max(0, len(items)-1))
            rows = [
                "ZERO / " + ("PKG" if page == 0 else "QUEUE") + f"  {len(items)}",
                f"LAN {'UP' if data['ethernet'] else 'DOWN'}   {data['free']/2**30:.1f} GiB free",
                f"FTP {int(ps4['ftp'])}   Installer {int(ps4['installer'])}",
            ]
            if items:
                item = items[index]
                rows.append(f"{index+1} {item['name']}")
                if page:
                    rows.append(item["state"] + " " + str(item.get("speed", 0)//1024) + " KiB/s")
                else:
                    rows.append(f"{item['size']/2**20:.1f} MiB")
        else:
            rows = ["ZERO / offline"]
        for y, line in enumerate(rows[:height-1]):
            win.addnstr(y, 0, line, max(width-1, 0), curses.A_REVERSE if not y else 0)
        if width > 1:
            win.addnstr(height-1, 0, "Tab page  j/k move  q exit", width-1)
        key = win.getch()
        if key in (ord("q"), 27):
            return
        if key in (9, curses.KEY_RIGHT, curses.KEY_LEFT):
            page = 1-page
            index = 0
        if key in (ord("j"), curses.KEY_DOWN):
            index += 1
        if key in (ord("k"), curses.KEY_UP):
            index = max(0, index-1)


if __name__ == "__main__":
    curses.wrapper(screen)
