#!/usr/bin/env python3
import argparse
import curses
import curses.textpad
import datetime
import importlib
import locale
import logging
import os
import re
import sys
import textwrap
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass, field

from zinolib.config import tcl
from zinolib.ritz import (
    NotConnectedError,
    ProtocolError,
    caseState,
    caseType,
    ritz,
)
from zinolib.ritz import (
    notifier as ritz_notifier,
)

import curitz.textpad as utf8textpad
from curitz import __version__
from curitz.culistbox import BoxElement, BoxSize, listbox
from curitz.reverse_dns import ReverseResolver

DEFAULT_PROFILE = "default"

# Seconds before the case list is rebuilt even if nothing has changed, so that
# the age and downtime columns keep ticking
CASE_LIST_MAX_AGE = 10


# holds object of configured colors
@dataclass(kw_only=True)
class ColorConfig:
    cRed: list[int] = field(default_factory=list)
    cYellow: list[int] = field(default_factory=list)
    cBlue: list[int] = field(default_factory=list)
    cGreen: list[int] = field(default_factory=list)
    cDefault: list[int] = field(default_factory=list)


Colors = ColorConfig()  # global

# Hotfix to fix OSX reporting only "UTF-8" on LC_CTYPE
try:
    loc = locale.getlocale()
except ValueError:
    loc = None, None
if loc == (None, None) and os.environ["LC_CTYPE"] == "UTF-8":
    locale.setlocale(locale.LC_CTYPE, "en_US.UTF-8")
# End UTF-8 Hotfix

table_structure_no_id = (
    "{selected:1} "
    "{opstate:11} "
    "{admstate:8} "
    "{age:9} "
    "{downtime:3} "
    "{router:16} "
    "{port:14} "
    "{description}"
)
table_structure_id = (
    "{selected:1}{id:5} "
    "{opstate:11} "
    "{admstate:8} "
    "{age:9} "
    "{downtime:3} "
    "{router:16} "
    "{port:14} "
    "{description}"
)
table_structure = table_structure_no_id

cases = {}  # type: ignore
cases_selected = []
cases_selected_last = []  # type: ignore

screen_size = None
lb = None
session = None
notifier = None
casefilter_re = re.compile("")

log = logging.getLogger("cuRitz")

# Try to import DNSpython
try:
    import dns.resolver
    import dns.reversename

    resolver = dns.resolver.Resolver()
    resolver.lifetime = 1
    resolver.timeout = 1
except ImportError as E:
    log.error("Failed to load DNSPython {}".format(E))


class Config:
    def __init__(self, dict_=None, **kwargs):
        if dict_:
            self.__dict__.update(dict_)
        self.__dict__.update(kwargs)


def dns_reverse_resolver(address):
    """Reverse-resolve `address` without blocking the caller.

    Returns the address itself until a background worker has resolved it; see
    :mod:`curitz.reverse_dns`.  Callers are redraw paths that run once per
    keypress, so this must never do I/O of its own.

    :param address: an IP address, as a string or anything `str()` accepts.
    :return: the resolved name, or the address as a string.
    """
    return reverse_resolver.lookup(address)


def ptr_lookup(address):
    """Look up the PTR record for `address`.  Blocks; worker threads only.

    :param address: an IP address, as a string.
    :return: the name the address reverse-resolves to.
    :raises NameError: if dnspython could not be imported, which is how this
        module keeps it a soft dependency at runtime.
    :raises Exception: whatever dnspython raises for a failed lookup.
    """
    return str(resolver.query(dns.reversename.from_address(address), "PTR")[0])


reverse_resolver = ReverseResolver(ptr_lookup)


def updateStatus(screen, text):
    try:
        global screen_size
        screen.addnstr(0, screen_size.length - 16, "{:<16}".format(text[:16]), 100)
        screen.noutrefresh()
        screen.refresh()
        curses.doupdate()
    except curses.error:
        # This matches when the display size is quite small
        pass


def interfaceRenamer(s):
    s = s.replace("HundredGigE", "Hu")
    s = s.replace("GigabitEthernet", "Gi")
    s = s.replace("TenGigiabitEthernet", "Te")
    s = s.replace("TenGigE", "Te")
    s = s.replace("FastEthernet", "Fa")
    s = s.replace("Port-channel", "Po")
    s = s.replace("Loopback", "Lo")
    s = s.replace("Tunnel", "Tu")
    s = s.replace("Ethernet", "Eth")
    s = s.replace("Vlan", "Vl")
    return s


def uiShowLogWindow(screen, heading, lines, config):
    (screen_y, screen_x) = screen.getmaxyx()

    if screen_y < 30:
        box_h = screen_y - 10
    else:
        box_h = 30
    box = listbox(
        box_h, screen_x, 4, 0, current_selected_arrow=config.arrow, lr_border=False
    )

    # Display box on the midle of screen
    box.heading = heading
    box.clear()
    for _line in lines:
        box.add(_line)

    box.draw()
    screen.noutrefresh()
    curses.doupdate()

    while True:
        x = screen.getch()
        if x == -1:
            pass
        elif x == curses.KEY_UP:
            box.go_one_row_up()

        elif x == curses.KEY_DOWN:
            box.go_one_row_down()

        elif x == curses.KEY_NPAGE:
            box.go_one_page_down()

        elif x == curses.KEY_PPAGE:
            box.go_one_page_up()
        else:
            return
        box.draw()
        screen.noutrefresh()
        curses.doupdate()


def plugin_loader(plugin_name, filename):
    """Loads a plugin class from a external file"""
    try:
        log.info("Loading plugin from: {}".format(filename))
        spec = importlib.util.spec_from_file_location("plugin", filename)
        foo = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(foo)
        mod = getattr(foo, plugin_name)
        return mod
    except Exception:
        log.error(traceback.format_exc())
        return None


def import_plugins(dir):
    """Imports all plugins from a directory"""
    plugins = {}
    try:
        for _ in os.listdir(dir):
            if _.endswith(".py"):
                pl_name = _[0:-3]
                pl = plugin_loader(pl_name, dir + "/" + _)
                if pl:
                    try:
                        plugins[pl_name] = pl()
                    except Exception:
                        log.error(traceback.format_exc())
    except FileNotFoundError:
        pass
    return plugins


def actionPlugin(screen, caseid):
    plugins = {}
    plugins.update(
        import_plugins(
            os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
            + "/action_plugin"
        )
    )
    plugins.update(
        import_plugins(os.path.expanduser("/usr/share/curitz/action_plugin"))
    )
    plugins.update(import_plugins(os.path.expanduser("~/.curitz/action_plugin")))

    pkeys = list(plugins.keys())
    try:
        box = listbox(9, 62, 4, 9)
        for k in pkeys:
            box.add(plugins[k].description or "UNKNOWN PLUGIN")
        box.heading = "Select plugin"

        box.draw()
        screen.noutrefresh()
        curses.doupdate()

        while True:
            x = screen.getch()
            if x == -1:
                pass
            elif x == curses.KEY_UP:
                box.go_one_row_up()

            elif x == curses.KEY_DOWN:
                box.go_one_row_down()

            elif x == curses.KEY_ENTER or x == 13 or x == 10:
                if not pkeys:
                    log.debug("No plugin in list, exiting plugin manager")
                    return
                log.debug(pkeys)
                log.debug(box.active_element)
                try:
                    plugins[pkeys[box.active_element]].action(screen, cases[caseid])
                    return
                except Exception:
                    log.error("traceback while executing actionplugin:")
                    log.error(traceback.format_exc())
                    return

            elif x == 27 or x == ord("q") or x == ord("Q"):  # ESC and Q
                raise KeyboardInterrupt("ESC pressed")

            box.draw()
            curses.doupdate()
    except KeyboardInterrupt:
        box.clear()


def uiShowHistory(screen, caseid, config):
    global cases
    lines = []
    updateStatus(screen, "Waiting...")
    for line in cases[caseid].history:
        lines.append("{} {}".format(line["date"], line["header"]))
        for _line in line["log"]:
            for wrapped_line in textwrap.wrap(_line, 76, break_long_words=False):
                lines.append("  {}".format(wrapped_line))
    updateStatus(screen, "")
    uiShowLogWindow(
        screen,
        "History Case {} - {}".format(caseid, cases[caseid].get("descr", "")),
        lines,
        config,
    )


def uiShowLog(screen, caseid, config):
    global cases
    screen_x = screen.getmaxyx()[1]

    lines = []
    updateStatus(screen, "Waiting...")
    for line in cases[caseid].log:
        for _line in textwrap.wrap(
            "{} {}".format(line["date"], line["header"]),
            screen_x - 4,
            break_long_words=False,
        ):
            lines.append("{}".format(_line))
    updateStatus(screen, "")
    uiShowLogWindow(
        screen,
        "System Log Case {} - {}".format(caseid, cases[caseid].get("descr", "")),
        lines,
        config,
    )


def uiShowAttr(screen, caseid, config):
    global cases
    lines = []
    for line in cases[caseid].keys():
        lines.append("{:<15} : {:>}".format(line, repr(cases[caseid][line])))

    uiShowLogWindow(
        screen,
        "Case {} - {}".format(caseid, cases[caseid].get("descr", "")),
        lines,
        config,
    )


def strfdelta(tdelta, fmt):
    """
    Snipped from: https://stackoverflow.com/questions/8906926/formatting-python-timedelta-objects/17847006
    """
    d = {"days": tdelta.days}
    d["hours"], rem = divmod(tdelta.seconds, 3600)
    d["minutes"], d["seconds"] = divmod(rem, 60)
    return fmt.format(**d)


def downtimeShortner(td):
    log.debug(td)
    if td.days > 0:
        return "{:2d}d".format(td.days)
    if td.seconds < 60:
        return "{:2d}s".format(td.seconds)
    if td.seconds / 60 < 60:
        return "{:2.0f}m".format(td.seconds / 60)
    if td.seconds / 60 / 60 < 60:
        return "{:2.0f}h".format(td.seconds / 60 / 60)


def uiloop(screen, config):
    global lb, session, notifier, cases, table_structure, screen_size

    curses.noecho()
    curses.cbreak()
    screen.keypad(1)
    screen.timeout(1 * 1000)  # mSec timeout
    if not init_colors(config):
        return

    safely_set_cursor_visibility(0)
    screen_size = BoxSize(*screen.getmaxyx())
    if config.kiosk:
        lb = listbox(
            screen_size.height - 1,
            screen_size.length,
            1,
            0,
            current_selected_arrow=config.arrow,
        )
    else:
        lb = listbox(
            screen_size.height - 4,
            screen_size.length,
            1,
            0,
            current_selected_arrow=config.arrow,
        )

    screen.clear()
    screen.refresh()

    with ritz(
        config.Server, username=config.User, password=config.Secret, timeout=30
    ) as session:
        with ritz_notifier(session) as notifier:
            try:
                runner(screen, config)
            except KeyboardInterrupt:
                pass


def init_colors(config):
    try:
        curses.start_color()
        curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(10, curses.COLOR_RED, curses.COLOR_BLACK)
        curses.init_pair(11, curses.COLOR_YELLOW, curses.COLOR_BLACK)
        curses.init_pair(12, curses.COLOR_CYAN, curses.COLOR_BLACK)
        curses.init_pair(13, curses.COLOR_GREEN, curses.COLOR_BLACK)
        config_color(config)
        return True
    except curses.error:
        sys.stderr.write("You need a color terminal to run cuRitz\n")
    return False


def config_color(config):
    global Colors
    if config.nocolor:
        Colors = ColorConfig(
            cRed=[curses.A_BOLD],
            cDefault=[curses.A_NORMAL],
        )
    else:
        Colors = ColorConfig(
            cRed=[curses.color_pair(10)],
            cYellow=[curses.color_pair(11)],
            cBlue=[curses.color_pair(12)],
            cGreen=[curses.color_pair(13)],
            cDefault=[curses.color_pair(0)],
        )


def sortCases(casedict, pattern, field="lasttrans"):
    cases_sorted = []
    for key in sorted(
        cases,
        key=lambda k: (
            0 if cases[k].get("state") == caseState.IGNORED else 1,
            cases[k]._attrs[field],
        ),
    ):
        # Filter not set
        if not pattern.pattern:
            cases_sorted.append(key)
            continue
        # Filter set, check each case
        for lookup in ("type", "state", "router", "descr", "port"):
            case = cases[key]
            if lookup in case._attrs and pattern.search(str(case.get(lookup))):
                cases_sorted.append(key)
                break

    return reversed(cases_sorted)


def create_case_list(config):
    global cases, lb, cases_selected, casefilter_re
    visible_cases = cases.keys()
    sorted_cases = sortCases(cases, casefilter_re, field="updated")

    rows = []
    lb.heading = table_structure.format(
        id="  ID",
        selected="S",
        opstate="OpState",
        admstate="AdmState",
        router="Router",
        port="Port",
        description="Description",
        age=" Age",
        downtime="Dt",
    )
    for c in sorted_cases:
        if c in visible_cases:
            case = cases[c]
            try:
                age = datetime.datetime.now() - case.opened
                common = {}
                common["id"] = case.id
                common["selected"] = "*" if case.id in cases_selected else " "
                common["router"] = case.router
                common["admstate"] = case.state.value[:7]
                common["age"] = strfdelta(age, "{days:2d}d {hours:02}:{minutes:02}")
                common["priority"] = case.priority
                if "downtime" in case.keys():
                    common["downtime"] = downtimeShortner(case.downtime)
                else:
                    common["downtime"] = ""

                color = []

                if case.type == caseType.PORTSTATE:
                    if case.state in [caseState.IGNORED]:
                        color = Colors.cBlue
                    elif case.state in [caseState.CLOSED]:
                        color = Colors.cGreen
                    elif (
                        case.portstate in ["down", "lowerLayerDown"]
                        and case.state == caseState.OPEN
                    ):
                        color = Colors.cRed
                    elif case.portstate in [
                        "down",
                        "lowerLayerDown",
                    ] and case.state in [caseState.WORKING, caseState.WAITING]:
                        color = Colors.cYellow
                    rows.append(
                        BoxElement(
                            case.id,
                            table_structure.format(
                                **common,
                                opstate="PORT %s" % case.portstate[0:5],
                                port=interfaceRenamer(case.port),
                                description=case.get("descr", ""),
                            ),
                            color,
                        )
                    )
                elif case.type == caseType.BGP:
                    if case.state in [caseState.IGNORED]:
                        color = Colors.cBlue
                    elif case.state in [caseState.CLOSED]:
                        color = Colors.cGreen
                    elif case.bgpos == "down" and case.state == caseState.OPEN:
                        color = Colors.cRed
                    elif case.bgpos == "down" and case.state in [
                        caseState.WORKING,
                        caseState.WAITING,
                    ]:
                        color = Colors.cYellow
                    rows.append(
                        BoxElement(
                            case.id,
                            table_structure.format(
                                **common,
                                opstate="BGP  %s" % case.bgpos[0:5],
                                port="AS{}".format(case.remote_as),
                                description="%s %s"
                                % (
                                    dns_reverse_resolver(str(case.remote_addr)),
                                    case.get("lastevent", ""),
                                ),
                            ),
                            color,
                        )
                    )
                elif case.type == caseType.BFD:
                    if case.state in [caseState.IGNORED]:
                        color = Colors.cBlue
                    elif case.state in [caseState.CLOSED]:
                        color = Colors.cGreen
                    elif case.bfdstate == "down" and case.state == caseState.OPEN:
                        color = Colors.cRed
                    elif case.bfdstate == "down" and case.state in [
                        caseState.WORKING,
                        caseState.WAITING,
                    ]:
                        color = Colors.cYellow

                    try:
                        port = case.bfdaddr
                    except Exception:
                        port = "ix {}".format(case.bfdix)
                    rows.append(
                        BoxElement(
                            case.id,
                            table_structure.format(
                                **common,
                                opstate="BFD  %s" % case.bfdstate[0:5],
                                port=str(port),
                                description="{}, {}".format(
                                    case.get("neigh_rdns"), case.get("lastevent")
                                ),
                            ),
                            color,
                        )
                    )
                elif case.type == caseType.REACHABILITY:
                    if case.state in [caseState.IGNORED]:
                        color = Colors.cBlue
                    elif case.state in [caseState.CLOSED]:
                        color = Colors.cGreen
                    elif (
                        case.reachability == "no-response"
                        and case.state == caseState.OPEN
                    ):
                        color = Colors.cRed
                    elif case.reachability == "no-response" and case.state in [
                        caseState.WORKING,
                        caseState.WAITING,
                    ]:
                        color = Colors.cYellow
                    rows.append(
                        BoxElement(
                            case.id,
                            table_structure.format(
                                **common,
                                opstate=case.reachability,
                                port="",
                                description="",
                            ),
                            color,
                        )
                    )
                elif case.type == caseType.ALARM:
                    if case.state in [caseState.IGNORED]:
                        color = Colors.cBlue
                    elif case.state in [caseState.CLOSED]:
                        color = Colors.cGreen
                    elif case.alarm_count > 0 and case.state == caseState.OPEN:
                        color = Colors.cRed
                    elif case.alarm_count > 0 and case.state in [
                        caseState.WORKING,
                        caseState.WAITING,
                    ]:
                        color = Colors.cYellow
                    rows.append(
                        BoxElement(
                            case.id,
                            table_structure.format(
                                **common,
                                opstate="ALRM {}".format(case.alarm_type),
                                port="",
                                description=case.lastevent,
                            ),
                            color,
                        )
                    )
                else:
                    log.error("Unable to create table for case {}".format(case.id))
                    log.error(repr(case._attrs))
            except Exception:
                log.exception(
                    "Exception while createing table entry for case {}".format(case.id)
                )
                log.fatal(repr(case._attrs))
                raise

    lb.set_elements(rows)


def doKeepalive():
    try:
        session.case(0)
    except ProtocolError:
        pass


def runner(screen, config):
    global cases, cases_selected, screen_size, table_structure
    # Get all data for the first time
    cases = {}
    cases_selected = []

    draw(screen, config.Server)
    caselist = session.get_caseids()
    for c in caselist:
        try:
            case = session.case(c)
        except Exception:
            continue
        cases[case.id] = case
        elements = int((len(cases) / len(caselist)) * 20)
        screen.addstr(
            9,
            10,
            "[{:-<20}] Loaded {} of {} cases".format(
                "=" * elements, len(cases), len(caselist)
            ),
        )
        screen.refresh()

    screen.clear()
    screen.refresh()

    # Every case that is going to arrive has arrived, so from here on an empty
    # list means the filter matched nothing, not that we are still loading
    lb.empty_message = "Nothing to display"

    create_case_list(config)
    draw(screen, config.Server)

    last_rebuild = time.time()
    # needs_rebuild means "rebuild the case list, then repaint": a rebuild
    # always implies a repaint, so no handler needs to ask for both.
    # needs_repaint on its own means "repaint only", which is O(visible rows).
    needs_rebuild = False
    needs_repaint = False
    keepalive = time.time()
    selection_time = time.time()

    while True:
        x = screen.getch()

        if curses.is_term_resized(*screen_size):
            # Screen is resized.  Row text is built at full width and truncated
            # by listbox.draw(), so a resize needs no rebuild.  Anyone adding a
            # width-aware column has to revisit this
            needs_repaint = True
            screen_size = BoxSize(*screen.getmaxyx())
            if config.kiosk:
                lb.resize(screen_size.height - 1, screen_size.length)
            else:
                lb.resize(screen_size.height - 4, screen_size.length)
            updateStatus(screen, "refreshed")

        while poll(config):
            needs_rebuild = True
            updateStatus(screen, "Polling")

        updateStatus(screen, "ch:{:3}".format(x))

        if x == -1:
            # Nothing happened, check for changes
            pass

        elif x == ord("q"):
            # Q pressed, Exit application
            return

        elif x == curses.KEY_UP:
            needs_repaint = True
            lb.go_one_row_up()

        elif x == curses.KEY_DOWN:
            needs_repaint = True
            lb.go_one_row_down()

        elif x == curses.KEY_NPAGE:
            needs_repaint = True
            lb.go_one_page_down()

        elif x == curses.KEY_PPAGE:
            needs_repaint = True
            lb.go_one_page_up()

        elif x == ord("p"):
            uiPollCases(cases_to_act_on(lb, cases, cases_selected))

        elif x == ord("f"):
            # Change Filter
            uiSimpleFilterWindow(screen, config.UTF8)
            needs_rebuild = True
            lb.active_element = 0

        elif x == ord("m"):
            # Clear flapping
            uiCFlapCases(cases_to_act_on(lb, cases, cases_selected))

        elif x == ord("x"):
            needs_rebuild = True
            selection_time = time.time()

            # (de)select a element
            caseid = case_under_cursor(screen, lb, cases)
            if caseid is not None:
                toggle_selection(caseid, cases_selected)

        elif x == ord("*"):
            needs_rebuild = True
            selection_time = time.time()

            # (de)select a case and step down to the next one, so that marking
            # a run of them needs no arrow keys in between.  The last row is
            # where it stops: the listbox will not move the cursor off the end
            caseid = case_under_cursor(screen, lb, cases)
            if caseid is not None:
                toggle_selection(caseid, cases_selected)
                lb.go_one_row_down()

        elif x == ord("X"):
            needs_rebuild = True
            cases_tmp = list(cases_selected)
            cases_selected.clear()
            for case in cases_selected_last:
                if case in cases:
                    # Only add cases that still exists
                    cases_selected.append(case)
            cases_selected_last.clear()
            cases_selected_last.extend(cases_tmp)

        elif x == ord("c"):
            needs_rebuild = True
            # Clear selection
            cases_selected.clear()

        elif x == ord("u"):
            needs_rebuild = True
            # Update selected cases
            uiUpdateCases(
                screen, cases_to_act_on(lb, cases, cases_selected), config.UTF8
            )

        elif x == ord("U"):
            needs_rebuild = True
            # Update selected cases
            caseids = cases_to_act_on(lb, cases, cases_selected)
            uiUpdateCases(screen, caseids, config.UTF8)
            uiSetState(screen, caseids, config)

        elif x == ord("i"):
            needs_rebuild = True
            # Update selected cases
            if "{id" in table_structure:
                table_structure = table_structure_no_id
            else:
                table_structure = table_structure_id

        elif x == ord("s"):
            needs_rebuild = True
            # Update selected cases
            uiSetState(screen, cases_to_act_on(lb, cases, cases_selected), config)

        elif x == ord("y"):
            needs_rebuild = True
            cases_to_delete = []
            for id in cases:
                if cases[id].state == caseState.CLOSED:
                    cases_to_delete.append(id)
            for id in cases_to_delete:
                cases.pop(id, None)
                if id in cases_selected:
                    cases_selected.remove(id)

        elif x == ord("1"):
            # A plugin is handed the live case object and may change it
            needs_rebuild = True
            caseid = case_under_cursor(screen, lb, cases)
            if caseid is not None:
                actionPlugin(screen, caseid)

        elif x == ord("="):
            needs_repaint = True
            caseid = case_under_cursor(screen, lb, cases)
            if caseid is not None:
                uiShowAttr(screen, caseid, config)

        elif x == curses.KEY_ENTER or x == 10 or x == 13:  # [ENTER], CR or LF
            needs_repaint = True
            caseid = case_under_cursor(screen, lb, cases)
            if caseid is not None:
                uiShowHistory(screen, caseid, config)

        elif x == ord("l"):
            # [ENTER], CR or LF
            needs_repaint = True
            caseid = case_under_cursor(screen, lb, cases)
            if caseid is not None:
                uiShowLog(screen, caseid, config)

        elif x == ord("\f"):  # Ctrl-L
            # A message written directly to the terminal (e.g. by wall) is
            # invisible to curses. Force a full refresh even for unchanged rows.
            screen.clearok(True)
            screen.refresh()
            needs_repaint = True

        if cases_selected:
            if time.time() - selection_time > 300:
                cases_selected_last.clear()
                cases_selected_last.extend(cases_selected)
                cases_selected.clear()
                needs_rebuild = True

        # Rebuilding the case list is O(number of cases); repainting is only
        # O(visible rows).  Cursor movement changes neither the sort order nor
        # any row's text, so it must never trigger a rebuild.
        if needs_rebuild or time.time() - last_rebuild > CASE_LIST_MAX_AGE:
            last_rebuild = time.time()
            needs_rebuild = False
            needs_repaint = True  # a rebuilt list is worthless unless drawn
            create_case_list(config)

        if needs_repaint:
            needs_repaint = False
            draw(screen, config.Server)

        if time.time() - keepalive > 60:
            keepalive = time.time()
            updateStatus(screen, "Sending keepalive")
            doKeepalive()
            updateStatus(screen, "")


def toggle_selection(caseid: int, selection: list[int]) -> None:
    """Add a case to the selection, or remove it if it is already there.

    :param caseid: the id of the case to toggle
    :param selection: the list of selected case ids, modified in place
    :return: None
    """
    if caseid in selection:
        selection.remove(caseid)
    else:
        selection.append(caseid)


def case_under_cursor(screen, box, known_cases):
    """The id of the case under the cursor, telling the operator if there is none.

    :param screen: the screen to report on
    :param box: the listbox holding the case rows
    :param known_cases: the cases by id
    :return: the case id, or None if there is no case to act on
    """
    caseid = active_case_id(box, known_cases)
    if caseid is None:
        updateStatus(screen, "No case here")
    return caseid


def cases_to_act_on(box, known_cases, selection):
    """The cases the next action applies to.

    Those the operator has selected, or else the one under the cursor.  The
    selection is filtered against the known cases as belt and braces; poll()
    already prunes it when it drops a case.

    :param box: the listbox holding the case rows
    :param known_cases: the cases by id
    :param selection: the case ids the operator has selected
    :return: a list of case ids, empty if there is nothing to act on
    """
    if selection:
        return [caseid for caseid in selection if caseid in known_cases]
    caseid = active_case_id(box, known_cases)
    return [caseid] if caseid is not None else []


def active_case_id(box, known_cases):
    """The id of the case under the cursor.

    The cursor can outlive the case it is on: poll() drops cases in the same
    pass of the loop that dispatches the keypress, and the list is not rebuilt
    until after the key has been handled.

    :param box: the listbox holding the case rows
    :param known_cases: the cases by id
    :return: the case id, or None if the list is empty or the case has gone
        away since the list was last rebuilt
    """
    element = box.active
    if element is None or element.id not in known_cases:
        return None
    return element.id


def draw(screen, server):

    screen_size = BoxSize(*screen.getmaxyx())
    screen.erase()
    screen.addstr(
        0, 0, "cuRitz version {}  -  {}".format(__version__, server), curses.A_BOLD
    )
    screen.addstr(
        screen_size.height - 3,
        0,
        "<=>=Display attributes  m=Clear Flapping   i=Show/Hide ID   X=Restore last selection"[
            : screen_size.length - 1
        ],
    )  # noqa
    screen.addstr(
        screen_size.height - 2,
        0,
        "s=Set Stats u=Update History U=Update History and Set State f=Filter y=Remove Closed p=poll"[
            : screen_size.length - 1
        ],
    )  # noqa
    screen.addstr(
        screen_size.height - 1,
        0,
        "<ENTER>=Show history <UP/DOWN>=Navigate q=Quit l=Show Logs x=(de)select *=(de)select+move c=Clear selection"[
            : screen_size.length - 1
        ],
    )  # noqa
    screen.noutrefresh()
    lb.draw()
    curses.doupdate()


def uiPollCases(caseids):
    for case in caseids:
        cases[case].poll()


def uiCFlapCases(caseids):
    for case in caseids:
        if cases[case].type == caseType.PORTSTATE:
            cases[case].clear_flapping()


def uiUpdateCases(screen, caseids, utf8=False):
    if not caseids:
        return
    update = uiUpdateCaseWindow(screen, len(caseids), utf8)
    if update:
        for case in caseids:
            cases[case].add_history(update)


def uiSetState(screen, caseids, config):
    if not caseids:
        return
    new_state = uiSetStateWindow(screen, len(caseids), config)
    if new_state:
        for case in caseids:
            cases[case].set_state(new_state)
        # Remove selection when case is closed
        # It's not posilbe to change the case when it's closed on the server
        cases_selected_last.clear()
        cases_selected_last.extend(cases_selected)
        cases_selected.clear()


def uiSetStateWindow(screen, number, config):
    try:
        box = listbox(9, 62, 4, 9, current_selected_arrow=config.arrow)
        box.heading = "Set state on {} cases".format(number)
        box.add("DON'T CHANGE")
        box.add("Open")
        box.add("Working")
        box.add("wAiting")
        box.add("coNfirm-wait")
        box.add("Ignored")
        box.add("Closed")
        box.draw()
        screen.noutrefresh()
        curses.doupdate()

        while True:
            x = screen.getch()
            if x == -1:
                pass
            elif x == curses.KEY_UP:
                box.go_one_row_up()

            elif x == curses.KEY_DOWN:
                box.go_one_row_down()

            elif x == ord("o") or x == ord("O"):
                box.active_element = 1
            elif x == ord("w") or x == ord("W"):
                box.active_element = 2
            elif x == ord("a") or x == ord("A"):
                box.active_element = 3
            elif x == ord("n") or x == ord("N"):
                box.active_element = 4
            elif x == ord("i") or x == ord("I"):
                box.active_element = 5
            elif x == ord("c") or x == ord("C"):
                box.active_element = 6
            elif x == curses.KEY_ENTER or x == 13 or x == 10:
                if box.active_element == 0:
                    raise KeyboardInterrupt("No Change pressed")
                else:
                    return box.active.lower()
            elif x == 27 or x == ord("q") or x == ord("Q"):  # ESC and Q
                raise KeyboardInterrupt("ESC pressed")

            box.draw()
            curses.doupdate()

    except KeyboardInterrupt:
        box.clear()
    return ""


def uiUpdateCaseWindow(screen, number, utf8=False):
    (screen_y, screen_x) = screen.getmaxyx()

    border = curses.newwin(9, screen_x, 4, 0)
    textbox = curses.newwin(5, screen_x - 2, 6, 1)
    border.box()
    border.addstr(0, 1, "Add new history line")
    border.addstr(8, 1, "Ctrl+C to Abort    Ctrl+G to send    Ctrl+H = Backspace")
    border.addstr(1, 1, "{} case(s) selected for update".format(number))
    border.refresh()
    if utf8:
        p = utf8textpad.Textbox(textbox)
    else:
        p = curses.textpad.Textbox(textbox)

    with show_visible_cursor():
        try:
            text = p.edit()
        except KeyboardInterrupt:
            return ""

    return text


def uiSimpleFilterWindow(screen, utf8=False):
    global casefilter_re
    usage = "Ctrl+C to Abort    [ENTER] OK    Ctrl+H = Backspace"

    border = curses.newwin(9, 62, 4, 9)
    textbox = curses.newwin(1, 60, 6, 10)
    textbox.addstr(0, 0, casefilter_re.pattern)
    border.box()
    border.addstr(0, 1, "Filter Generator (python regexp)")
    border.addstr(8, 1, usage)
    border.refresh()
    if utf8:
        p = utf8textpad.Textbox(textbox)
    else:
        p = curses.textpad.Textbox(textbox)

    with show_visible_cursor():
        while True:
            try:
                text = p.edit()
            except KeyboardInterrupt:
                break
            casefilter = text.strip()
            pattern, error = compile_filter(casefilter)
            if not error:
                casefilter_re = pattern
                log.debug(repr(casefilter))
                break

            show_error_in_filterwindow(border, error)

    return True


def compile_filter(casefilter: str) -> tuple[re.Pattern | None, str]:
    """Compile filter pattern ONCE, with error-handling

    On valid pattern: returns (pattern object, empty error string)
    On invalid pattern: returns (None, error-string)
    """
    try:
        return re.compile(casefilter, re.IGNORECASE), ""
    except re.error as e:
        return None, str(e)


def show_error_in_filterwindow(box, error: str):
    """Alter existing filter window to show error"""
    TEXT_WIDTH = 55
    # This line MUST be the same length as "usage" in the actual filter box
    usage = "Edit then press ENTER to retry    Ctrl+C to go back"

    box.addstr(4, 1, "This looks like an invalid regular expression!", *Colors.cRed)
    box.addstr(6, 4, str(error)[:TEXT_WIDTH].ljust(TEXT_WIDTH))
    box.addstr(8, 1, usage)
    box.refresh()


def poll(config):
    global cases, cases_selected, notifier
    update = notifier.poll()
    if update:
        log.debug("Updating case: {}  {}".format(update.id, update.info))
        if update.id not in cases:
            if update.type != "state":
                # Update on unknown case thats not a state update
                # We just exit and wait for a state on that object
                return
        if update.type == "state":
            states = update.info.split(" ")
            if states[1] == "closed" and config.autoremove:
                log.debug(
                    "Automatically removing {} because of autoremove argument".format(
                        update.id
                    )
                )
                cases.pop(update.id, None)
                log.debug("List after remove: {}".format(cases.keys()))
                if update.id in cases_selected:
                    cases_selected.remove(update.id)
            else:
                cases[update.id] = session.case(update.id)
        elif update.type == "attr":
            cases[update.id] = session.case(update.id)
        elif update.type == "history":
            pass
        elif update.type == "log":
            pass
        elif update.type == "scavenged":
            cases.pop(update.id, None)
            if update.id in cases_selected:
                cases_selected.remove(update.id)
        else:
            log.debug("unknown notify entry: %s for id %s" % (update.type, update.id))
            return False
        return True
    return False


def parse_args(args_list=None):
    parser = argparse.ArgumentParser(description="Process some integers.")
    parser.add_argument(
        "-p", "--profile", default=DEFAULT_PROFILE, help="use Zino profile"
    )
    parser.add_argument("--profiles", action="store_true", help="List Zino profiles")
    parser.add_argument(
        "-c", "--config", default="~/.ritz.tcl", help="zino config file"
    )
    parser.add_argument(
        "--nocolor", action="store_true", help="Show client in black-n-white mode"
    )
    parser.add_argument("--debug", action="store_true", help="write debug logfile")
    parser.add_argument(
        "--kiosk", action="store_true", help="Hides all keybinding fields"
    )
    parser.add_argument(
        "--autoremove", action="store_true", help="Automatically remove closed cases"
    )
    parser.add_argument(
        "--arrow", action="store_true", help="Use arrow for current element marker"
    )
    encoding_parser = parser.add_mutually_exclusive_group()
    encoding_parser.add_argument(
        "--utf8",
        action="store_true",
        default=False,
        help="Force usage of UTF8 encoding",
    )
    encoding_parser.add_argument(
        "--ascii",
        action="store_false",
        dest="utf8",
        help="Force usage of ASCII encoding",
    )
    args = parser.parse_args(args_list)
    return args


def build_config(conf, args):
    profile = getattr(args, "profile", DEFAULT_PROFILE)
    config = Config(conf.get(profile, {}))
    config.UTF8 = getattr(args, "utf8", False)
    bool_config_args = ("kiosk", "autoremove", "nocolor")
    for arg in bool_config_args:
        setattr(config, arg, getattr(args, arg, False))
    config.arrow = ">" if getattr(args, "arrow", False) else ""
    return config


def main():
    args = parse_args()

    try:
        if args.config:
            conf = read_config(args.config)
        else:
            conf = read_config("~/.ritz.tcl")
    except FileNotFoundError as E:
        sys.stderr.write("Unable to load configuration for curitz:\n")
        sys.exit("{}".format(E))

    if args.debug:
        log.setLevel(logging.DEBUG)
        log.addHandler(logging.FileHandler("curitz.log"))

    if args.profile:
        if args.profile not in conf.keys():
            print("List of zino profiles:")
            for profile in conf.keys():
                print("  {}".format(profile))
            sys.exit("Unable to find profile {}".format(args.profile))

    if args.profiles:
        print("List of zino profiles:")
        for profile in conf.keys():
            print("  {}".format(profile))
        sys.exit(0)

    config = build_config(conf, args)
    try:
        curses.wrapper(uiloop, config)
    except TimeoutError:
        sys.exit("Connection lost with the zino server...")

    except NotConnectedError as E:
        sys.exit("Unable to contact Zino: {}".format(E))


def read_config(filename):
    """Read and parse a .ritz.tcl config file

    Deliberately does not use zinolib's own ``parse_tcl_config()``: since
    zinolib 1.0 that wrapper reduces its argument to a bare filename and
    looks for that in a fixed list of directories. It therefore ignores any
    path given to ``-c``, and cannot find the default ``~/.ritz.tcl`` at all.

    :param filename: path to the config file, ``~`` is expanded
    :return: dict mapping profile name to a dict of that profile's config keys
    :raises FileNotFoundError: if the file does not exist
    """
    return tcl.parse(tcl.load(filename))


@contextmanager
def show_visible_cursor():
    safely_set_cursor_visibility(1)
    try:
        yield
    finally:
        safely_set_cursor_visibility(0)


def safely_set_cursor_visibility(visibility):
    try:
        curses.curs_set(visibility)
    except Exception:
        pass


if __name__ == "__main__":
    main()
