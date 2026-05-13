# -*- coding: UTF-8 -*-
import addonHandler
import globalPluginHandler
import scriptHandler
import gui
import wx
from gui import guiHelper
from gui.settingsDialogs import SettingsPanel
from gui import settingsDialogs
import config
import ui
import webbrowser
import threading
import urllib.parse
import urllib.request
import json
import re
import nvwave
import os
import xml.etree.ElementTree as ET
import html as _html
import email.utils as _email_utils
from datetime import datetime, timezone
try:
    from ._onjGithubUpdater import GitHubReleaseUpdater
except Exception:
    GitHubReleaseUpdater = None

addonHandler.initTranslation()

ADDON_NAME = "newsFusion"

# ---- Config ----
_CONFIG_SPEC = {
    "soundsEnabled": "boolean(default=True)",
    # Guardian API key is optional; if set, Guardian items can load full bodyText quickly.
    "guardianApiKey": "string(default=)",
    "maxItemsPerFeed": "integer(default=40, min=5, max=200)",
    "autoRefreshOnOpen": "boolean(default=True)",
    "preferGuardianApiForText": "boolean(default=True)",

    # Feed management / aggregation
    "includeDefaultFeeds": "boolean(default=True)",
    # JSON-encoded list of {"name": "...", "url": "..."}
    "customFeedsJson": "string(default=)",
    "dedupeEnabled": "boolean(default=True)",
    "topStoriesMax": "integer(default=25, min=5, max=200)",
}

# Curated UK-first feeds (MVP). Users can expand later by editing code or we can add UI in a future version.
_DEFAULT_FEEDS = [
    ("BBC News (UK)", "https://feeds.bbci.co.uk/news/uk/rss.xml"),
    ("BBC News (Politics)", "https://feeds.bbci.co.uk/news/politics/rss.xml"),
    ("Sky News (UK)", "https://feeds.skynews.com/feeds/rss/uk.xml"),
    ("Sky News (Politics)", "https://feeds.skynews.com/feeds/rss/politics.xml"),
    ("The Guardian (UK)", "https://www.theguardian.com/uk-news/rss"),
    ("The Guardian (Politics)", "https://www.theguardian.com/politics/rss"),
]



def _getCustomFeeds():
    """Return list of (name, url) from config JSON."""
    raw = str(_s().get("customFeedsJson", "") or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
        out = []
        if isinstance(data, list):
            for it in data:
                if not isinstance(it, dict):
                    continue
                name = str(it.get("name") or "").strip()
                url = str(it.get("url") or "").strip()
                if name and url:
                    out.append((name, url))
        return out
    except Exception:
        return []

def _setCustomFeeds(feeds):
    """Persist list of (name, url) to config JSON."""
    payload = []
    for name, url in feeds or []:
        n = str(name or "").strip()
        u = str(url or "").strip()
        if n and u:
            payload.append({"name": n, "url": u})
    _s()["customFeedsJson"] = json.dumps(payload, ensure_ascii=False)

def _loadFeeds():
    """Combine default feeds (optional) + user custom feeds."""
    feeds = []
    if _coerce_bool(_s().get("includeDefaultFeeds", True), True):
        feeds.extend(list(_DEFAULT_FEEDS))
    feeds.extend(_getCustomFeeds())
    # remove exact duplicates by url (keep first)
    seen = set()
    out = []
    for name, url in feeds:
        u = str(url or "").strip()
        if not u:
            continue
        key = u.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append((str(name or "").strip() or u, u))
    return out

_TRACKING_PARAM_PREFIXES = ("utm_",)
_TRACKING_PARAMS = {
    "fbclid", "gclid", "igshid", "mc_cid", "mc_eid", "cmpid", "ocid", "ns_campaign", "ns_mchannel",
    "ns_source", "ns_linkname", "ns_fee", "ns_vr", "ref", "s", "smid",
}

def _normalizeUrl(url):
    """Remove common tracking params to improve de-dupe."""
    u = str(url or "").strip()
    if not u:
        return ""
    try:
        p = urllib.parse.urlsplit(u)
        q = urllib.parse.parse_qsl(p.query, keep_blank_values=True)
        q2 = []
        for k, v in q:
            kl = (k or "").lower()
            if any(kl.startswith(pref) for pref in _TRACKING_PARAM_PREFIXES):
                continue
            if kl in _TRACKING_PARAMS:
                continue
            q2.append((k, v))
        query = urllib.parse.urlencode(q2, doseq=True)
        # drop fragment
        p2 = p._replace(query=query, fragment="")
        out = urllib.parse.urlunsplit(p2)
        # normalize trailing slash
        if out.endswith("/") and len(out) > 10:
            out = out[:-1]
        return out
    except Exception:
        return u

def _dedupeItems(items):
    """De-dupe by normalized URL, then by (source,title) if URL missing."""
    if not _coerce_bool(_s().get("dedupeEnabled", True), True):
        return list(items or [])
    seen = set()
    out = []
    for it in items or []:
        url = _normalizeUrl(it.get("url") or "")
        title = str(it.get("title") or "").strip().lower()
        source = str(it.get("source") or "").strip().lower()
        key = url.lower() if url else f"{source}|{title}"
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out


def _ensureConfig():
    try:
        spec = config.conf.spec
        if ADDON_NAME not in spec:
            spec[ADDON_NAME] = {}
        for k, v in _CONFIG_SPEC.items():
            spec[ADDON_NAME][k] = v
    except Exception:
        pass
    if ADDON_NAME not in config.conf:
        config.conf[ADDON_NAME] = {}
    s = config.conf[ADDON_NAME]
    for k in _CONFIG_SPEC.keys():
        s.get(k)

def _s():
    _ensureConfig()
    return config.conf[ADDON_NAME]

def _coerce_bool(val, default=False):
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        v = val.strip().lower()
        if v in ("1", "true", "yes", "y", "on"):
            return True
        if v in ("0", "false", "no", "n", "off", ""):
            return False
    return default

def _getInt(val, default, minv=None, maxv=None):
    try:
        i = int(val)
    except Exception:
        i = default
    if minv is not None:
        i = max(minv, i)
    if maxv is not None:
        i = min(maxv, i)
    return i

def _addonPath(*parts):
    try:
        a = addonHandler.getCodeAddon()
        base = a.path
    except Exception:
        base = os.path.dirname(__file__)
    return os.path.join(base, *parts)

def _playSound(filename):
    try:
        if not _coerce_bool(_s().get("soundsEnabled", True), True):
            return
        path = _addonPath("sounds", filename)
        path = os.path.normpath(path)
        if os.path.isfile(path):
            nvwave.playWaveFile(path)
    except Exception:
        pass

def _httpGet(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": "newsFusion (NVDA addon)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()

def _httpGetJson(url, timeout=12):
    data = _httpGet(url, timeout=timeout)
    return json.loads(data.decode("utf-8", errors="replace"))

def _stripHtml(s):
    """Very small HTML-to-text helper suitable for RSS descriptions/content."""
    if not s:
        return ""
    # Decode entities first
    s = _html.unescape(s)
    # Remove script/style blocks
    s = re.sub(r"(?is)<(script|style)\b.*?>.*?</\1>", " ", s)
    # Convert <br> and <p> into line breaks
    s = re.sub(r"(?i)<\s*br\s*/?\s*>", "\n", s)
    s = re.sub(r"(?i)</\s*p\s*>", "\n\n", s)
    # Remove all tags
    s = re.sub(r"(?is)<[^>]+>", " ", s)
    # Collapse whitespace
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()

def _parseDate(dtStr):
    """Return ISO-ish string for display, plus a sortable timestamp."""
    if not dtStr:
        return ("", 0)
    # RSS pubDate is typically RFC2822
    try:
        tup = _email_utils.parsedate_tz(dtStr)
        if tup:
            ts = _email_utils.mktime_tz(tup)
            d = datetime.fromtimestamp(ts, tz=timezone.utc)
            # Display in local-ish readable format without assuming locale formats
            return (d.strftime("%Y-%m-%d %H:%M UTC"), int(ts))
    except Exception:
        pass
    return (dtStr.strip(), 0)

def _guessSourceName(feedName, link):
    n = (feedName or "").strip()
    if n:
        return n
    u = (link or "").lower()
    if "bbc." in u:
        return "BBC"
    if "sky" in u:
        return "Sky News"
    if "theguardian" in u or "guardian" in u:
        return "The Guardian"
    return "News"

def _fetchFeed(feedName, url):
    """Fetch and parse a feed into normalized items."""
    raw = _httpGet(url, timeout=15)
    # Some feeds use utf-8; handle safely
    txt = raw.decode("utf-8", errors="replace")

    # ElementTree doesn't like some control chars; remove a few common offenders.
    txt = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", txt)

    root = ET.fromstring(txt)
    items = []

    # RSS 2.0
    for it in root.findall(".//item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        pub = (it.findtext("pubDate") or "").strip()
        # description is often HTML
        desc = (it.findtext("description") or "").strip()

        # content:encoded may exist
        content = ""
        for child in list(it):
            tag = child.tag
            if isinstance(tag, str) and tag.endswith("encoded"):
                content = (child.text or "").strip()
                break

        displayDate, ts = _parseDate(pub)
        if not title or not link:
            continue
        items.append({
            "title": title,
            "url": link,
            "published": displayDate,
            "ts": ts,
            "source": _guessSourceName(feedName, link),
            "feed": feedName or _guessSourceName(feedName, link),
            "summaryHtml": content or desc or "",
        })

    # Atom feeds (fallback)
    if not items:
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        for entry in root.findall(".//atom:entry", ns):
            title = (entry.findtext("atom:title", default="", namespaces=ns) or "").strip()
            linkEl = entry.find("atom:link[@rel='alternate']", ns) or entry.find("atom:link", ns)
            link = (linkEl.get("href") if linkEl is not None else "").strip()
            updated = (entry.findtext("atom:updated", default="", namespaces=ns) or "").strip()
            summary = (entry.findtext("atom:summary", default="", namespaces=ns) or "").strip()
            displayDate, ts = _parseDate(updated)
            if not title or not link:
                continue
            items.append({
                "title": title,
                "url": link,
                "published": displayDate,
                "ts": ts,
                "source": _guessSourceName(feedName, link),
                "feed": feedName or _guessSourceName(feedName, link),
                "summaryHtml": summary or "",
            })

    # Sort newest first if timestamps exist
    items.sort(key=lambda x: x.get("ts", 0), reverse=True)
    limit = _getInt(_s().get("maxItemsPerFeed", 40), 40, 5, 200)
    return items[:limit]

def _isGuardianUrl(url):
    u = (url or "").lower()
    return ("theguardian.com" in u) and ("/" in u)

def _guardianApiText(url):
    """
    Fetch Guardian article text via Guardian Content API (bodyText).
    Needs an API key in settings.
    """
    key = str(_s().get("guardianApiKey", "") or "").strip()
    if not key:
        return ""
    # Guardian content API expects the path after domain.
    # Example: https://www.theguardian.com/uk-news/2026/feb/03/...
    m = re.match(r"^https?://www\.theguardian\.com/(.+)$", url.strip(), re.I)
    if not m:
        return ""
    path = m.group(1)
    apiUrl = "https://content.guardianapis.com/" + urllib.parse.quote(path, safe="/")
    params = {
        "api-key": key,
        "show-fields": "headline,byline,bodyText",
    }
    apiUrl = apiUrl + "?" + urllib.parse.urlencode(params)
    j = _httpGetJson(apiUrl, timeout=15)
    content = (j or {}).get("response", {}).get("content", {})
    fields = (content or {}).get("fields", {}) if isinstance(content, dict) else {}
    body = str(fields.get("bodyText") or "").strip()
    headline = str(fields.get("headline") or "").strip()
    byline = str(fields.get("byline") or "").strip()
    out = ""
    if headline:
        out += headline + "\n"
    if byline:
        out += byline + "\n"
    if out:
        out += "\n"
    out += body
    return out.strip()

# ---- Settings Panel ----
# ---- Settings Panel ----


def _inferFeedNameFromUrl(url):
    """Best-effort: fetch the feed and extract a human-friendly title.
    Returns '' on failure.
    """
    u = (url or "").strip()
    if not u:
        return ""
    try:
        raw = _httpGet(u, timeout=8)
        t = raw.decode("utf-8", errors="replace")
        t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", t)
        root = ET.fromstring(t)
        # RSS: <channel><title>
        chTitle = root.findtext(".//channel/title")
        if chTitle:
            return str(chTitle).strip()
        # Atom: <feed><title>
        atomTitle = root.findtext(".//{http://www.w3.org/2005/Atom}title")
        if atomTitle:
            return str(atomTitle).strip()
        atomTitle2 = root.findtext(".//title")
        if atomTitle2:
            # For RSS this may pick item titles; only use if it looks like a channel title
            return str(atomTitle2).strip()
    except Exception:
        pass
    # Fallback: domain
    try:
        netloc = urllib.parse.urlparse(u).netloc or ""
        if netloc.startswith("www."):
            netloc = netloc[4:]
        return netloc.strip()
    except Exception:
        return ""


class _FeedEditDialog(wx.Dialog):
    def __init__(self, parent, title, name="", url=""):
        super(_FeedEditDialog, self).__init__(
            parent,
            title=title,
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER
        )

        # Important: keep window parenting consistent to avoid wxSizer assertions.
        panel = wx.Panel(self)

        mainSizer = wx.BoxSizer(wx.VERTICAL)

        fg = wx.FlexGridSizer(2, 2, 8, 8)
        fg.AddGrowableCol(1, 1)

        fg.Add(wx.StaticText(panel, label=_("Name")), 0, wx.ALIGN_CENTER_VERTICAL)
        self.nameCtrl = wx.TextCtrl(panel)
        self.nameCtrl.SetValue(str(name or ""))
        fg.Add(self.nameCtrl, 1, wx.EXPAND)

        fg.Add(wx.StaticText(panel, label=_("Feed URL")), 0, wx.ALIGN_CENTER_VERTICAL)
        self.urlCtrl = wx.TextCtrl(panel)
        self.urlCtrl.SetValue(str(url or ""))
        fg.Add(self.urlCtrl, 1, wx.EXPAND)

        mainSizer.Add(fg, 1, wx.EXPAND | wx.ALL, 10)
        # Create buttons with the same parent as the sizer's containing window.
        # wx.Panel doesn't implement CreateButtonSizer, so we build a standard dialog button sizer manually.
        okBtn = wx.Button(panel, wx.ID_OK)
        cancelBtn = wx.Button(panel, wx.ID_CANCEL)

        btnSizer = wx.StdDialogButtonSizer()
        btnSizer.AddButton(okBtn)
        btnSizer.AddButton(cancelBtn)
        btnSizer.Realize()

        okBtn.SetDefault()
        mainSizer.Add(btnSizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)

        panel.SetSizer(mainSizer)

        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(panel, 1, wx.EXPAND)
        self.SetSizer(outer)

        self.SetMinSize((640, 220))
        self.Layout()
        wx.CallAfter(self.nameCtrl.SetFocus)

    def getValues(self):
        name = str(self.nameCtrl.GetValue() or "").strip()
        url = str(self.urlCtrl.GetValue() or "").strip()
        if url and not name:
            name = _inferFeedNameFromUrl(url)
        return (name, url)

class NewsFusionSettingsPanel(SettingsPanel):
    title = _("News Fusion")

    def makeSettings(self, sizer):
        _ensureConfig()
        s = _s()
        helper = guiHelper.BoxSizerHelper(self, sizer=sizer)

        self.soundsChk = helper.addItem(wx.CheckBox(self, label=_("Enable sounds")))
        self.soundsChk.SetValue(_coerce_bool(s.get("soundsEnabled", True), True))

        self.autoRefreshChk = helper.addItem(wx.CheckBox(self, label=_("Refresh feeds when opening the dialog")))
        self.autoRefreshChk.SetValue(_coerce_bool(s.get("autoRefreshOnOpen", True), True))

        self.dedupeChk = helper.addItem(wx.CheckBox(self, label=_("Remove duplicate stories")))
        self.dedupeChk.SetValue(_coerce_bool(s.get("dedupeEnabled", True), True))

        self.maxItems = helper.addLabeledControl(_("Max items per feed (5–200)"), wx.SpinCtrl, min=5, max=200)
        self.maxItems.SetValue(_getInt(s.get("maxItemsPerFeed", 40), 40, 5, 200))

        self.topStoriesMax = helper.addLabeledControl(_("Top Stories size (5–200)"), wx.SpinCtrl, min=5, max=200)
        self.topStoriesMax.SetValue(_getInt(s.get("topStoriesMax", 25), 25, 5, 200))

        helper.addItem(wx.StaticText(self, label=_("Optional: Guardian Content API key (enables full article text for Guardian links).")))
        self.guardianKey = helper.addItem(wx.TextCtrl(self))
        self.guardianKey.SetValue(str(s.get("guardianApiKey", "") or ""))

        self.prefGuardian = helper.addItem(wx.CheckBox(self, label=_("Prefer Guardian API for Guardian article text (if key is set)")))
        self.prefGuardian.SetValue(_coerce_bool(s.get("preferGuardianApiForText", True), True))

        helper.addItem(wx.StaticLine(self))
        self.includeDefaultsChk = helper.addItem(wx.CheckBox(self, label=_("Include built-in UK sources (BBC, Sky, Guardian)")))
        self.includeDefaultsChk.SetValue(_coerce_bool(s.get("includeDefaultFeeds", True), True))

        helper.addItem(wx.StaticText(self, label=_("Custom sources (RSS/Atom feeds):")))

        # ListCtrl for feeds
        self.feedList = helper.addItem(wx.ListCtrl(self, style=wx.LC_REPORT | wx.BORDER_SUNKEN))
        self.feedList.InsertColumn(0, _("Name"), width=220)
        self.feedList.InsertColumn(1, _("URL"), width=520)

        # Buttons
        btnRow = wx.BoxSizer(wx.HORIZONTAL)
        self.addBtn = wx.Button(self, label=_("&Add…"))
        self.editBtn = wx.Button(self, label=_("&Edit…"))
        self.removeBtn = wx.Button(self, label=_("&Remove"))
        self.upBtn = wx.Button(self, label=_("Move &Up"))
        self.downBtn = wx.Button(self, label=_("Move &Down"))
        for b in (self.addBtn, self.editBtn, self.removeBtn, self.upBtn, self.downBtn):
            btnRow.Add(b, 0, wx.RIGHT, 6)
        helper.addItem(btnRow)

        self._customFeeds = list(_getCustomFeeds())
        self._refreshFeedList()

        self.addBtn.Bind(wx.EVT_BUTTON, self.onAddFeed)
        self.editBtn.Bind(wx.EVT_BUTTON, self.onEditFeed)
        self.removeBtn.Bind(wx.EVT_BUTTON, self.onRemoveFeed)
        self.upBtn.Bind(wx.EVT_BUTTON, self.onMoveUp)
        self.downBtn.Bind(wx.EVT_BUTTON, self.onMoveDown)

    def _refreshFeedList(self):
        self.feedList.DeleteAllItems()
        for name, url in self._customFeeds:
            idx = self.feedList.InsertItem(self.feedList.GetItemCount(), name)
            self.feedList.SetItem(idx, 1, url)

    def _getSelectedIndex(self):
        i = self.feedList.GetFirstSelected()
        return i if i != -1 else None

    def onAddFeed(self, evt):
        dlg = _FeedEditDialog(self, _("Add feed"))
        if dlg.ShowModal() == wx.ID_OK:
            name, url = dlg.getValues()
            if url and not name:
                name = _inferFeedNameFromUrl(url)
            if name and url:
                self._customFeeds.append((name, url))
                self._refreshFeedList()
        dlg.Destroy()

    def onEditFeed(self, evt):
        idx = self._getSelectedIndex()
        if idx is None:
            ui.message(_("Select a feed first."))
            return
        name, url = self._customFeeds[idx]
        dlg = _FeedEditDialog(self, _("Edit feed"), name=name, url=url)
        if dlg.ShowModal() == wx.ID_OK:
            n, u = dlg.getValues()
            if u and not n:
                n = _inferFeedNameFromUrl(u)
            if n and u:
                self._customFeeds[idx] = (n, u)
                self._refreshFeedList()
        dlg.Destroy()

    def onRemoveFeed(self, evt):
        idx = self._getSelectedIndex()
        if idx is None:
            ui.message(_("Select a feed first."))
            return
        del self._customFeeds[idx]
        self._refreshFeedList()

    def onMoveUp(self, evt):
        idx = self._getSelectedIndex()
        if idx is None or idx <= 0:
            return
        self._customFeeds[idx - 1], self._customFeeds[idx] = self._customFeeds[idx], self._customFeeds[idx - 1]
        self._refreshFeedList()
        self.feedList.Select(idx - 1)

    def onMoveDown(self, evt):
        idx = self._getSelectedIndex()
        if idx is None or idx >= len(self._customFeeds) - 1:
            return
        self._customFeeds[idx + 1], self._customFeeds[idx] = self._customFeeds[idx], self._customFeeds[idx + 1]
        self._refreshFeedList()
        self.feedList.Select(idx + 1)

    def onSave(self):
        s = _s()
        s["soundsEnabled"] = bool(self.soundsChk.GetValue())
        s["autoRefreshOnOpen"] = bool(self.autoRefreshChk.GetValue())
        s["dedupeEnabled"] = bool(self.dedupeChk.GetValue())
        s["maxItemsPerFeed"] = int(self.maxItems.GetValue())
        s["topStoriesMax"] = int(self.topStoriesMax.GetValue())
        s["guardianApiKey"] = str(self.guardianKey.GetValue() or "").strip()
        s["preferGuardianApiForText"] = bool(self.prefGuardian.GetValue())
        s["includeDefaultFeeds"] = bool(self.includeDefaultsChk.GetValue())
        _setCustomFeeds(self._customFeeds)

def _registerSettings():
    try:
        settingsDialogs.NVDASettingsDialog.categoryClasses.append(NewsFusionSettingsPanel)
    except Exception:
        pass

_registerSettings()

# ---- Main dialog ----
class NewsFusionDialog(wx.Dialog):
    def __init__(self, parent):
        super(NewsFusionDialog, self).__init__(parent, title=_("News Fusion"), style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)

        _ensureConfig()

        mainSizer = wx.BoxSizer(wx.VERTICAL)

        # Top row: filter + refresh
        topSizer = wx.BoxSizer(wx.HORIZONTAL)
        self.filter = wx.TextCtrl(self, style=wx.TE_PROCESS_ENTER)
        topSizer.Add(self.filter, 1, wx.EXPAND | wx.ALL, 5)
        self.refreshBtn = wx.Button(self, label=_("&Refresh"))
        topSizer.Add(self.refreshBtn, 0, wx.ALL, 5)
        mainSizer.Add(topSizer, 0, wx.EXPAND)

        # Results tree: feeds as buckets
        self.results = wx.TreeCtrl(
            self,
            style=wx.TR_HIDE_ROOT | wx.TR_HAS_BUTTONS | wx.TR_LINES_AT_ROOT | wx.TR_SINGLE | wx.BORDER_SUNKEN
        )
        mainSizer.Add(self.results, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)

        # Article text
        self.article = wx.TextCtrl(self, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.BORDER_SUNKEN)
        mainSizer.Add(self.article, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)

        # Buttons
        btnSizer = wx.BoxSizer(wx.HORIZONTAL)
        self.openBtn = wx.Button(self, label=_("&Open in Browser"))
        self.clearBtn = wx.Button(self, label=_("C&lear"))
        self.closeBtn = wx.Button(self, label=_("&Close"))
        btnSizer.Add(self.openBtn, 0, wx.ALL, 5)
        btnSizer.Add(self.clearBtn, 0, wx.ALL, 5)
        btnSizer.AddStretchSpacer(1)
        btnSizer.Add(self.closeBtn, 0, wx.ALL, 5)
        mainSizer.Add(btnSizer, 0, wx.EXPAND)

        self.SetSizer(mainSizer)
        self.SetSize((760, 560))

        # Tree root + state
        self._root = self.results.AddRoot("root")
        self._treeDataByItem = {}  # treeItemId -> item dict
        self._bucketByFeed = {}    # feedName -> treeItemId bucket
        self._items = []           # latest fetched items (all feeds)
        self._feeds = _loadFeeds()  # current feed list
        self._currentUrl = None
        self._currentItem = None

        # Bindings
        self.filter.Bind(wx.EVT_TEXT_ENTER, self.onApplyFilter)
        self.refreshBtn.Bind(wx.EVT_BUTTON, self.onRefresh)

        self.results.Bind(wx.EVT_TREE_ITEM_ACTIVATED, self.onActivateTreeItem)
        self.results.Bind(wx.EVT_KEY_DOWN, self.onResultsKeyDown)
        self.results.Bind(wx.EVT_CHAR_HOOK, self.onResultsCharHook)

        self.openBtn.Bind(wx.EVT_BUTTON, self.onOpenBrowser)
        self.clearBtn.Bind(wx.EVT_BUTTON, self.onClear)
        self.closeBtn.Bind(wx.EVT_BUTTON, self.onClose)

        self.Bind(wx.EVT_CHAR_HOOK, self.onCharHook)
        self.Bind(wx.EVT_CLOSE, self.onClose)

        self.openBtn.Enable(False)

        wx.CallAfter(self.filter.SetFocus)

        if _coerce_bool(_s().get("autoRefreshOnOpen", True), True):
            wx.CallAfter(self._autoRefresh)

    def _autoRefresh(self):
        # Avoid stealing focus: just refresh in background.
        self.onRefresh(None)

    def onCharHook(self, evt):
        key = evt.GetKeyCode()
        if key == wx.WXK_ESCAPE:
            self.onClose(None)
            return
        evt.Skip()

    def _setStatusText(self, text):
        self.article.SetValue(text)
        try:
            self.article.SetInsertionPoint(0)
        except Exception:
            pass

    def _clearResults(self):
        try:
            self.results.DeleteChildren(self._root)
        except Exception:
            pass
        self._treeDataByItem.clear()
        self._bucketByFeed.clear()
        self._currentItem = None
        self._currentUrl = None
        self.openBtn.Enable(False)

    def onClear(self, evt):
        self.filter.SetValue("")
        self._items = []
        self._clearResults()
        self._setStatusText("")
        wx.CallAfter(self.filter.SetFocus)

    def onClose(self, evt):
        # Hide to preserve content unless user clears
        try:
            self.Hide()
        except Exception:
            pass

    def onApplyFilter(self, evt):
        self._populateTreeFromItems(self._items, (self.filter.GetValue() or "").strip())

    def onRefresh(self, evt):
        self._setStatusText(_("Refreshing feeds…"))
        _playSound("search.wav")
        t = threading.Thread(target=self._refreshWorker, daemon=True)
        t.start()

    def _refreshWorker(self):
        allItems = []
        errors = []
        feeds = _loadFeeds()
        for feedName, url in feeds:
            try:
                items = _fetchFeed(feedName, url)
                # Tag with feedName explicitly
                for it in items:
                    it["feed"] = feedName
                allItems.extend(items)
            except Exception as e:
                errors.append(f"{feedName}: {e}")

        # Sort across feeds newest first
        allItems.sort(key=lambda x: x.get("ts", 0), reverse=True)

        # De-dupe (optional)
        allItems = _dedupeItems(allItems)

        wx.CallAfter(self._onRefreshDone, allItems, errors, feeds)

    def _onRefreshDone(self, items, errors, feeds):
        self._items = items or []
        self._feeds = feeds or []
        self._populateTreeFromItems(self._items, (self.filter.GetValue() or "").strip())
        if errors:
            self._setStatusText(_("Some feeds failed:\n") + "\n".join(errors))
            _playSound("error.wav")
        else:
            ui.message(_("News updated."))
            _playSound("done.wav")

    def _populateTreeFromItems(self, items, filt):
        self._clearResults()

        filt = (filt or "").strip().lower()
        feeds = list(getattr(self, "_feeds", None) or _loadFeeds())

        # Top Stories bucket (merged)
        topBucket = self.results.AppendItem(self._root, _("Top Stories"))
        self._bucketByFeed["__TOP__"] = topBucket

        # Create buckets for each feed
        for feedName, _url in feeds:
            bucket = self.results.AppendItem(self._root, feedName)
            self._bucketByFeed[feedName] = bucket

        # Filter first (so Top Stories respects it)
        filtered = []
        for it in items or []:
            title = str(it.get("title") or "")
            if filt and (filt not in title.lower()):
                summ = str(it.get("summaryHtml") or "")
                if filt not in summ.lower():
                    continue
            filtered.append(it)

        # Top Stories: newest across all feeds, limited
        topMax = _getInt(_s().get("topStoriesMax", 25), 25, 5, 200)
        topShown = 0
        for it in filtered[:topMax]:
            title = str(it.get("title") or "")
            dateStr = str(it.get("published") or "").strip()
            source = str(it.get("source") or "").strip()
            label = title
            if source:
                label = f"{source}: {label}"
            if dateStr:
                label = f"{label} ({dateStr})"
            node = self.results.AppendItem(topBucket, label)
            self._treeDataByItem[node] = it
            topShown += 1

        # Put items under their feed bucket
        shown = 0
        for it in filtered:
            title = str(it.get("title") or "")
            feed = str(it.get("feed") or "") or _("Other")

            bucket = self._bucketByFeed.get(feed)
            if not bucket:
                bucket = self.results.AppendItem(self._root, feed)
                self._bucketByFeed[feed] = bucket

            dateStr = str(it.get("published") or "").strip()
            label = title
            if dateStr:
                label = f"{title} ({dateStr})"

            node = self.results.AppendItem(bucket, label)
            self._treeDataByItem[node] = it
            shown += 1

        # Expand/collapse behavior (wikiFusion-style):
        # - Only "Top Stories" is expanded by default.
        # - Other feed buckets remain collapsed.
        try:
            # Collapse everything first (TreeCtrl can keep state otherwise).
            for _feedName, bucket in self._bucketByFeed.items():
                try:
                    self.results.Collapse(bucket)
                except Exception:
                    pass

            if self.results.ItemHasChildren(topBucket):
                self.results.Expand(topBucket)
        except Exception:
            pass

        # If a filter/search is active, focus the most relevant result (first in Top Stories).
        if filt:
            try:
                child, _cookie = self.results.GetFirstChild(topBucket)
                if child and child.IsOk():
                    self.results.SelectItem(child)
                    try:
                        self.results.EnsureVisible(child)
                    except Exception:
                        pass
            except Exception:
                pass

        if shown == 0 and topShown == 0:
            self._setStatusText(_("No items to show. Try Refresh, or clear the filter."))
        else:
            self._setStatusText(_("Select a story and press Enter to load. Ctrl+Enter opens in browser. Alt+O opens in browser."))

        try:
            self.results.SetFocus()
        except Exception:
            pass

    def _getSelectedLeaf(self):

        itemId = self.results.GetSelection()
        if not itemId.IsOk():
            return None, None
        data = self._treeDataByItem.get(itemId)
        return itemId, data

    def onActivateTreeItem(self, evt):
        _id, data = self._getSelectedLeaf()
        if not data:
            return
        self._loadItem(data, focusArticle=True)

    def onResultsKeyDown(self, evt):
        key = evt.GetKeyCode()
        if key == wx.WXK_RETURN:
            # plain Enter loads
            _id, data = self._getSelectedLeaf()
            if data:
                self._loadItem(data, focusArticle=True)
                return
        evt.Skip()

    def onResultsCharHook(self, evt):
        key = evt.GetKeyCode()

        # Ctrl+Enter opens in browser
        if key == wx.WXK_RETURN and evt.ControlDown():
            _id, data = self._getSelectedLeaf()
            if data:
                webbrowser.open(str(data.get("url") or ""))
                return

        # Alt+O opens current/selected in browser (matches wikiFusion style)
        if (key == ord("O") or key == ord("o")) and evt.AltDown():
            self._openCurrentOrSelected()
            return

        evt.Skip()

    def _openCurrentOrSelected(self):
        if self._currentUrl:
            webbrowser.open(self._currentUrl)
            return
        _id, data = self._getSelectedLeaf()
        if data and data.get("url"):
            webbrowser.open(str(data.get("url")))
            return
        ui.message(_("No item selected."))

    def onOpenBrowser(self, evt):
        self._openCurrentOrSelected()

    def _loadItem(self, item, focusArticle=False):
        self._currentItem = item
        self._currentUrl = str(item.get("url") or "").strip() or None
        self.openBtn.Enable(bool(self._currentUrl))
        self._setStatusText(_("Loading…"))
        t = threading.Thread(target=self._loadWorker, args=(item, focusArticle), daemon=True)
        t.start()

    def _loadWorker(self, item, focusArticle):
        try:
            title = str(item.get("title") or "").strip()
            url = str(item.get("url") or "").strip()
            feed = str(item.get("feed") or "").strip()
            source = str(item.get("source") or "").strip()
            published = str(item.get("published") or "").strip()

            text = ""

            # Guardian full text via API if configured
            if url and _isGuardianUrl(url) and _coerce_bool(_s().get("preferGuardianApiForText", True), True):
                apiText = _guardianApiText(url)
                if apiText:
                    text = apiText

            # Otherwise use feed-provided summary/content
            if not text:
                summary = str(item.get("summaryHtml") or "").strip()
                text = _stripHtml(summary)

            if not text:
                text = _("No text was provided by the feed. Try opening in browser.")

            header = []
            if title:
                header.append(title)
            meta = []
            if source:
                meta.append(source)
            if feed and feed != source:
                meta.append(feed)
            if published:
                meta.append(published)
            if meta:
                header.append(" - ".join(meta))
            header.append("")
            out = "\n".join(header) + text.strip() + "\n"

            wx.CallAfter(self._onLoadDone, out, focusArticle, None)
        except Exception as e:
            wx.CallAfter(self._onLoadDone, "", focusArticle, str(e))

    def _onLoadDone(self, text, focusArticle, err):
        if err:
            self._setStatusText(_("Failed to load: {0}").format(err))
            _playSound("error.wav")
            return

        self.article.SetValue(text)
        try:
            self.article.SetInsertionPoint(0)
        except Exception:
            pass
        _playSound("done.wav")
        ui.message(_("Loaded."))

        if focusArticle:
            wx.CallAfter(self.article.SetFocus)

# ---- Global plugin ----
class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    def __init__(self):
        super(GlobalPlugin, self).__init__()
        self._dlg = None
        self._updater = None
        if GitHubReleaseUpdater:
            self._updater = GitHubReleaseUpdater("newsFusion", "News Fusion", "OnjLouis", "newsFusion")
            self._updater.start()

    def terminate(self):
        if self._updater:
            self._updater.stop()
        return super(GlobalPlugin, self).terminate()

    @scriptHandler.script(description=_("Open News Fusion"))
    def script_openNewsFusion(self, gesture):
        if self._dlg and self._dlg.IsShown():
            try:
                self._dlg.Raise()
                self._dlg.SetFocus()
                return
            except Exception:
                pass
        if self._dlg is None:
            self._dlg = NewsFusionDialog(gui.mainFrame)
        self._dlg.Show()
        self._dlg.Raise()
        wx.CallAfter(self._dlg.filter.SetFocus)

    @scriptHandler.script(description=_("Check for News Fusion updates"))
    def script_checkForNewsFusionUpdate(self, gesture):
        if self._updater:
            wx.CallAfter(self._updater.checkNow, True)
        else:
            ui.message(_("Updater is not available"))

    __gestures = {
        "kb:NVDA+shift+w": "openNewsFusion",
    }
