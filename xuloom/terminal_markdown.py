"""Small Rich adapter: shared reference rules, terminal links and block streaming."""
from markdown_it.token import Token
from rich.markdown import Markdown
from xuloom.features.references import file_reference, web_reference, chat_reference, terminal_file_url
from xuloom.features.workspace_files import inspect_reference
import os
import re


def terminal_links(console):
    override = os.environ.get('XULOOM_HYPERLINKS')
    return override == '1' or override != '0' and console.is_terminal and console.color_system is not None and not console.legacy_windows


def file_url(target, cwd):
    if target:
        try:
            inspect_reference(cwd, target['path'])
            return terminal_file_url(target, cwd)
        except (ValueError, OSError, RuntimeError): pass
    return None


class TerminalMarkdown(Markdown):
    def __init__(self, text, cwd, *, links=True, local_files=True):
        super().__init__(text, hyperlinks=links)
        for block in self.parsed:
            if not block.children: continue
            children, output = block.children, []
            anchors = []
            for token in children:
                if token.type == 'link_open':
                    href = token.attrGet('href') or ''
                    target = file_reference(href)
                    safe = web_reference(href) or chat_reference(href) or (file_url(target, cwd) if local_files else None)
                    display = safe or (href if target and not local_files else None)
                    linked = bool(links and safe)
                    anchors.append((len(output), display, linked))
                    if linked:
                        token.attrs = {'href': safe}
                        output.append(token)
                elif token.type == 'link_close' and anchors:
                    index, href, linked = anchors.pop()
                    if linked:
                        output.append(token)
                    elif href and ''.join(item.content for item in output[index:]) != href:
                        # Rich adds another URL for ordinary link tokens with
                        # hyperlinks off. Emit just one explicit destination.
                        label = Token('text', '', 0)
                        label.content = ' (' + href + ')'
                        output.append(label)
                elif token.type == 'code_inline' and not anchors:
                    target, url = file_reference(token.content, inline=True), web_reference(token.content) or chat_reference(token.content)
                    href = url or (file_url(target, cwd) if local_files else None)
                    if href and links:
                        start, end = Token('link_open', 'a', 1), Token('link_close', 'a', -1)
                        start.attrSet('href', href)
                        output.extend([start, token, end])
                    else:
                        output.append(token)
                        if href and href != token.content:
                            label = Token('text', '', 0); label.content = ' (' + href + ')'; output.append(label)
                elif token.type == 'text' and not anchors and links:
                    offset = 0
                    for match in re.finditer(r'https?://[^\s<>]+', token.content):
                        url = match[0].rstrip('.,;:!?)]}')
                        if not web_reference(url): continue
                        before = Token('text', '', 0); before.content = token.content[offset:match.start()]
                        start, label, end = Token('link_open', 'a', 1), Token('text', '', 0), Token('link_close', 'a', -1)
                        start.attrSet('href', url); label.content = url
                        output.extend([before, start, label, end]); offset = match.start()+len(url)
                    tail = Token('text', '', 0); tail.content = token.content[offset:]; output.append(tail)
                else: output.append(token)
            block.children = output


class MarkdownStream:
    """Render complete blocks with Rich; keep incomplete links/fences buffered."""
    def __init__(self, console, cwd, links=True, local_files=True):
        self.console, self.cwd, self.links = console, cwd, links
        self.local_files = local_files
        self._block = []
        self._line = []
        self._fence = None
        self._references = False
        self._ended_cr = False

    def append(self, text):
        if not text:
            return
        if self._ended_cr and text.startswith("\n"):
            text = text[1:]
        self._ended_cr = text.endswith("\r")
        # Do not rescan the accumulated response on every streamed token. A
        # CRLF may even be split across two tokens on a Windows terminal.
        for part in text.splitlines(keepends=True):
            self._line.append(part)
            if not part.endswith(("\r", "\n")):
                continue
            line = "".join(self._line)
            self._line.clear()
            self._block.append(line)
            if self._references:
                continue
            match = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
            if match:
                marker = match[1]
                if self._fence is None:
                    self._fence = marker
                elif marker.startswith(self._fence) and not line[match.end():].strip():
                    self._fence = None
            elif self._fence is None:
                if not line.strip():
                    self.render("".join(self._block))
                    self._block.clear()
                elif re.search(r"\[[^\[\]\r\n]+\](?!\()", line):
                    # A later reference definition can resolve this label.
                    self._references = True

    def render(self, text):
        if text.strip():
            self.console.print(TerminalMarkdown(text, self.cwd, links=self.links, local_files=self.local_files),
                               soft_wrap=not self.console.is_terminal)

    def finish(self):
        self.render("".join(self._block) + "".join(self._line))
        self._block.clear()
        self._line.clear()
        self._fence = None
        self._references = self._ended_cr = False
