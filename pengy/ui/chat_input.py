"""Chat input widget for Pengy."""
import html
import mimetypes
import os
import tempfile
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget, QTextEdit, QHBoxLayout, QVBoxLayout,
    QPushButton, QLabel, QFileDialog, QMessageBox,
)
from PySide6.QtCore import Signal, Qt, QMimeData
from PySide6.QtGui import QKeyEvent, QImage, QPixmap, QTextCursor, QTextDocumentFragment

from pengy.ui.theme import chat_font, get_theme, scaled_size
from pengy.ui.icons import apply_button_icon, themed_icon
from pengy.core.text_attach import (
    MAX_FILE_BYTES, budget_for_model, oversized_reason, read_text_attachment,
)


_IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}


def _is_image_file(path: Path) -> bool:
    if path.suffix.lower() in _IMAGE_EXTENSIONS:
        return True
    mime, _ = mimetypes.guess_type(str(path))
    return bool(mime and mime.startswith("image/"))


_TEXT_EXTENSIONS = {
    '.txt', '.md', '.markdown', '.rst', '.json', '.xml', '.html', '.htm',
    '.css', '.js', '.ts', '.py', '.rb', '.go', '.rs', '.c', '.cpp', '.h',
    '.java', '.kt', '.swift', '.sh', '.bash', '.zsh', '.fish', '.ps1',
    '.yaml', '.yml', '.toml', '.ini', '.cfg', '.conf', '.config',
    '.env', '.csv', '.tsv', '.sql', '.graphql', '.proto', '.tf',
    '.log', '.diff', '.patch',
}


def _is_text_file(path: Path) -> bool:
    if path.suffix.lower() in _TEXT_EXTENSIONS:
        return True
    mime, _ = mimetypes.guess_type(str(path))
    if mime and mime.startswith("text/"):
        return True
    try:
        with open(path, "rb") as f:
            f.read(8192).decode("utf-8")
        return True
    except (UnicodeDecodeError, OSError):
        return False


def _local_file_paths(mime: QMimeData) -> list[Path]:
    """Local files carried by a drag, filtered to ones that still exist."""
    if not mime.hasUrls():
        return []
    return [Path(url.toLocalFile()) for url in mime.urls()
            if url.isLocalFile() and Path(url.toLocalFile()).is_file()]


def _image_from_mime(mime: QMimeData) -> Path | None:
    """Save an image carried by a drag to a temp file and return its path.

    Browsers, chat clients and screenshot tools hand images over as raw image
    data instead of a file URL, so a URL-only drop handler ignores them
    silently. Some sources provide both forms, so callers should try
    _local_file_paths() first and fall back to this.
    """
    if not mime.hasImage():
        return None
    img_data = mime.imageData()
    if isinstance(img_data, QPixmap):
        image = img_data.toImage()
    elif isinstance(img_data, QImage):
        image = img_data
    else:
        image = QImage(img_data)
    if image.isNull():
        return None
    fd, tmp_path = tempfile.mkstemp(suffix=".png", prefix="pengy_clip_")
    os.close(fd)
    if not image.save(tmp_path):
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return None
    return Path(tmp_path)


class _InputEdit(QTextEdit):
    submit_pressed = Signal()
    queue_recall = Signal(int)
    image_pasted = Signal(Path)
    files_dropped = Signal(list)
    file_drag_active = Signal(bool)

    # Grow with the text instead of scrolling inside a two-line box.
    # Unscaled px; run through scaled_size() so ui_scale still applies.
    _MIN_H = 40
    _MAX_H = 200

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setPlaceholderText("Type a message... (Enter to send, Shift+Enter for new line)")
        self.setAcceptRichText(False)
        self.setAcceptDrops(True)
        self._file_dragging = False
        self.apply_theme(get_theme())
        self.installEventFilter(self)
        self.textChanged.connect(self._autosize)

    def apply_theme(self, theme: dict[str, str]):
        self._theme = theme
        fixed_font = chat_font(theme)
        self.setFont(fixed_font)
        self.document().setDefaultFont(fixed_font)
        self._autosize()
        self.setStyleSheet(f"""
            QTextEdit {{
                background-color: {theme['input_bg']};
                color: {theme['input_fg']};
                border: 1px solid {theme['border']};
                border-radius: 8px;
                padding: 6px 10px;
            }}
            QTextEdit:focus {{
                border: 1px solid {theme['focus']};
            }}
            QTextEdit[fileDragActive="true"] {{
                border: 2px dashed {theme['focus']};
                background-color: {theme['selection']};
            }}
        """)

    def _autosize(self):
        """Resize the box to fit its content, clamped to [_MIN_H, _MAX_H]."""
        theme = getattr(self, "_theme", None) or get_theme()
        lo = scaled_size(self._MIN_H, theme)
        hi = scaled_size(self._MAX_H, theme)
        # Keep the document's wrap width in step with the widget, otherwise the
        # reported height lags a frame behind on the first character of a line.
        doc = self.document()
        doc.setTextWidth(self.viewport().width())
        margins = self.contentsMargins()
        chrome = int(doc.documentMargin() * 2) + margins.top() + margins.bottom() + 4
        wanted = int(doc.size().height()) + chrome
        self.setFixedHeight(max(lo, min(hi, wanted)))
        # Only scroll internally once we've hit the ceiling.
        self.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded if wanted > hi
            else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._autosize()

    def canInsertFromMimeData(self, source: QMimeData):
        return source.hasImage() or source.hasHtml() or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source: QMimeData):
        image_path = _image_from_mime(source)
        if image_path is not None:
            self.image_pasted.emit(image_path)
            return
        if source.hasHtml() and not source.hasText():
            self.insertPlainText(QTextDocumentFragment.fromHtml(source.html()).toPlainText())
        else:
            super().insertFromMimeData(source)

    def _set_file_dragging(self, active: bool):
        if self._file_dragging != active:
            self._file_dragging = active
            self.file_drag_active.emit(active)

    def dragEnterEvent(self, event):
        mime = event.mimeData()
        if _local_file_paths(mime) or mime.hasImage():
            self._set_file_dragging(True)
            event.acceptProposedAction()
        else:
            self._set_file_dragging(False)
            event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def dragLeaveEvent(self, event):
        self._set_file_dragging(False)
        event.accept()

    def dropEvent(self, event):
        self._set_file_dragging(False)
        mime = event.mimeData()
        paths = _local_file_paths(mime)
        if paths:
            self.files_dropped.emit(paths)
            event.acceptProposedAction()
            return
        image_path = _image_from_mime(mime)
        if image_path is not None:
            self.image_pasted.emit(image_path)
            event.acceptProposedAction()
            return
        event.ignore()

    def eventFilter(self, obj, event):
        # Filter KeyPress, not KeyRelease. On release the newline has already
        # been inserted (visible flicker, then stripped again on submit), and
        # releasing Shift before Enter in a Shift+Enter chord left the release
        # event with no modifier set — which sent the half-written message.
        if obj is self and event.type() == QKeyEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self.submit_pressed.emit()
                    return True
            # Up/Down on an *empty* composer step through the messages queued while
            # a turn runs, so a thought typed mid-turn can be edited instead of
            # being sent verbatim when the turn ends. Only an empty composer is
            # intercepted: with text in it, Up/Down must keep moving the cursor.
            if (event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down)
                    and not event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
                    and self.toPlainText() == ""):
                self.queue_recall.emit(-1 if event.key() == Qt.Key.Key_Up else 1)
                return True
        return super().eventFilter(obj, event)


class ChatInputWidget(QWidget):
    message_sent = Signal(str, list)
    # Up (-1) / Down (+1) pressed on an empty composer: recall a queued message.
    queue_recall_requested = Signal(int)
    # Enter on an empty composer. MainWindow releases the oldest queued message if
    # one is waiting, so a queue parked by Stop can be drained without retyping.
    empty_submit = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._attachments: list[Path] = []
        self._theme = get_theme()
        self._turn_running = False
        self._setup_ui()
        self.apply_theme(self._theme)

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)

        # Queue strip -- the messages typed while a turn was running. Above the
        # chips row so it reads as "what happens next", directly over the composer.
        # Hidden until something is waiting.
        self._queue_label = QLabel()
        self._queue_label.setObjectName("queueLabel")
        self._queue_label.setWordWrap(True)
        self._queue_label.hide()
        layout.addWidget(self._queue_label)

        # File chips row — hidden until something is attached
        self._chips_row = QWidget()
        chips_layout = QHBoxLayout(self._chips_row)
        chips_layout.setContentsMargins(2, 0, 2, 0)
        chips_layout.setSpacing(4)
        chips_layout.addStretch()
        self._chips_row.hide()
        layout.addWidget(self._chips_row)

        # Input row: attach button + text edit
        input_row = QWidget()
        row_layout = QHBoxLayout(input_row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(4)

        self._attach_btn = QPushButton()
        self._attach_btn.setFixedSize(scaled_size(36, self._theme), scaled_size(36, self._theme))
        self._attach_btn.setToolTip("Attach a file (text or image)")
        self._attach_btn.setAccessibleName("Attach a file")
        self._attach_btn.clicked.connect(self._pick_file)
        row_layout.addWidget(self._attach_btn)

        self._edit = _InputEdit()
        self._edit.submit_pressed.connect(self._on_submit)
        self._edit.queue_recall.connect(self.queue_recall_requested)
        self._edit.image_pasted.connect(self._on_image_pasted)
        self._edit.files_dropped.connect(self._attach_files)
        self._edit.file_drag_active.connect(self.show_drop_cue)
        row_layout.addWidget(self._edit)

        layout.addWidget(input_row)

        self._drop_hint = QLabel("Drop files to attach")
        self._drop_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._drop_hint.setAccessibleName("Drop files to attach")
        self._drop_hint.hide()
        layout.addWidget(self._drop_hint)

    def can_accept_drag(self, mime: QMimeData) -> bool:
        """Whether the payload of a drag can be attached here.

        Exposed so a window-wide drop target can share this widget's rules
        instead of duplicating them.
        """
        return bool(_local_file_paths(mime)) or mime.hasImage()

    def handle_drop(self, mime: QMimeData) -> bool:
        """Attach a dropped payload. Returns True if anything was taken."""
        paths = _local_file_paths(mime)
        if paths:
            self._attach_files(paths)
            return True
        image_path = _image_from_mime(mime)
        if image_path is not None:
            self._on_image_pasted(image_path)
            return True
        return False

    def show_drop_cue(self, active: bool):
        """Toggle the "drop to attach" affordance for the current drag."""
        self._drop_hint.setVisible(active)
        self._edit.setProperty("fileDragActive", active)
        # Re-polish to refresh the hover-only border without changing the draft.
        self._edit.style().unpolish(self._edit)
        self._edit.style().polish(self._edit)
        self._edit.update()

    # ── Queue of messages typed while a turn runs ──────────────────

    def set_queue_state(self, previews: list[str], held: bool, running: bool):
        """Render the queue strip (hidden when ``previews`` is empty) and say what
        Enter will do.

        The placeholder is the only always-visible statement of that, so it tracks
        the turn rather than the queue: it must be right even with nothing queued.
        """
        if self._turn_running != running:
            self._turn_running = running
            self._edit.setPlaceholderText(
                "Pengy is working — type your next message and press Enter to queue it"
                if running else
                "Type a message... (Enter to send, Shift+Enter for new line)"
            )

        if not previews:
            self._queue_label.clear()
            self._queue_label.hide()
            return

        if held:
            hint = "held after Stop — Enter to send"
        elif running:
            hint = "sends when this turn ends — ↑ edit newest · ↓ edit oldest"
        else:
            hint = "Enter to send — ↑ edit newest · ↓ edit oldest"

        # html.escape, then the newline-to-<br> conversion Qt needs.
        lines = [f"⏳ Queued ({len(previews)}) · {html.escape(hint)}"]
        for i, preview in enumerate(previews, 1):
            lines.append(f"{i}. {html.escape(preview)}")
        self._queue_label.setText("<br>".join(lines))
        self._queue_label.show()

    def set_composer_text(self, text: str):
        """Put text back in the composer (a queued message recalled for editing)."""
        self._edit.setPlainText(text)
        self._edit.moveCursor(QTextCursor.MoveOperation.End)
        self._edit.setFocus()

    def attach_paths(self, paths):
        """Attach files by path -- used to re-attach a recalled message's images."""
        self._attach_files(list(paths))

    def composer_empty(self) -> bool:
        """True when there is nothing to send: no text and no attachments."""
        return not self._edit.toPlainText() and not self._attachments

    def apply_theme(self, theme: dict[str, str]):
        self._theme = theme
        self._edit.apply_theme(theme)
        self._queue_label.setStyleSheet(
            f"color: {theme['fg']}; background: {theme['selection']}; "
            f"border: 1px solid {theme['border']}; border-radius: 6px; padding: 3px 6px;"
        )
        self._drop_hint.setStyleSheet(
            f"color: {theme['focus']}; background: {theme['selection']}; "
            f"border: 1px dashed {theme['focus']}; border-radius: 6px; padding: 3px;"
        )
        sz = scaled_size(36, theme)
        self._attach_btn.setFixedSize(sz, sz)
        apply_button_icon(self._attach_btn, "attach", theme, size=18)
        self._attach_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent;
                color: {theme['fg']};
                border: 1px solid {theme['border']};
                border-radius: 6px;
            }}
            QPushButton:hover {{ background: {theme['hover']}; }}
        """)

    def _pick_file(self):
        path_str, _ = QFileDialog.getOpenFileName(self, "Attach File")
        if not path_str:
            return
        path = Path(path_str)
        self._attach_files([path])

    def _attach_files(self, paths: list[Path]):
        unsupported = []
        oversized = []
        for path in paths:
            if not path.is_file() or not (_is_text_file(path) or _is_image_file(path)):
                unsupported.append(path.name)
            elif _is_text_file(path) and oversized_reason(path.stat().st_size):
                # A text file bigger than the ceiling is not prompt input; say so
                # when it is attached, not when the request fails at the endpoint.
                oversized.append(f"{path.name} ({path.stat().st_size / (1024 * 1024):.1f} MB)")
            elif path not in self._attachments:
                self._attachments.append(path)
                self._add_chip(path)
        if oversized:
            QMessageBox.warning(
                self, "File Too Large",
                "Not attached, over the "
                f"{MAX_FILE_BYTES // 1024} KB limit:\n" + "\n".join(oversized),
            )
        if unsupported:
            QMessageBox.warning(
                self, "Cannot Attach File",
                "Unsupported file(s): " + ", ".join(unsupported) + "\n"
                "Supported: text files and images (JPEG, PNG, GIF, WebP).",
            )

    def _add_chip(self, path: Path):
        chip = QWidget()
        chip.setStyleSheet(
            f"background:{self._theme['selection']}; border:1px solid {self._theme['border']}; border-radius:4px;"
        )
        chip_layout = QHBoxLayout(chip)
        chip_layout.setContentsMargins(5, 2, 3, 2)
        chip_layout.setSpacing(3)

        icon_label = QLabel()
        icon_label.setPixmap(themed_icon(
            "image" if _is_image_file(path) else "file", self._theme["fg"]
        ).pixmap(14, 14))
        icon_label.setStyleSheet("border:none; background:transparent;")
        chip_layout.addWidget(icon_label)

        name_label = QLabel(path.name)
        name_label.setStyleSheet(f"font-size:11px; color:{self._theme['fg']}; border:none; background:transparent;")
        chip_layout.addWidget(name_label)

        remove = QPushButton()
        remove.setFixedSize(16, 16)
        remove.setAccessibleName(f"Remove {path.name}")
        apply_button_icon(remove, "close", self._theme, size=10,
                          color_role="muted", active_role="danger")
        remove.setStyleSheet(f"""
            QPushButton {{ background: transparent; border: none; border-radius: 3px; }}
            QPushButton:hover {{ background: {self._theme['hover']}; }}
        """)
        remove.clicked.connect(lambda: self._remove_chip(path, chip))
        chip_layout.addWidget(remove)

        # Insert before the trailing stretch
        cl = self._chips_row.layout()
        cl.insertWidget(cl.count() - 1, chip)
        self._chips_row.show()

    def _remove_chip(self, path: Path, chip: QWidget):
        if path in self._attachments:
            self._attachments.remove(path)
        # Detach from the parent before the deferred delete. deleteLater() alone
        # leaves the chip in _chips_row's child list, so a later teardown walks a
        # freed QObject (QObject::~QObject -> setParent_helper) and segfaults when
        # DeferredDelete has not been delivered yet (e.g. the pytest run).
        chip.setParent(None)
        chip.deleteLater()
        if not self._attachments:
            self._chips_row.hide()

    def _clear_chips(self):
        cl = self._chips_row.layout()
        while cl.count() > 1:
            item = cl.takeAt(0)
            if item.widget():
                # takeAt() removes the layout item, not the child: detach from
                # _chips_row too, or the deferred delete leaves a dangling child
                # that crashes a later widget teardown (see _remove_chip).
                item.widget().setParent(None)
                item.widget().deleteLater()
        self._chips_row.hide()

    def _on_image_pasted(self, path: Path):
        if path not in self._attachments:
            self._attachments.append(path)
            self._add_chip(path)

    def _on_submit(self):
        text = self._edit.toPlainText().strip()
        if not text and not self._attachments:
            # Enter on an empty composer is not a no-op any more: it releases the
            # oldest queued message (MainWindow decides; a Stop parks the queue, and
            # this is how it gets going again). Nothing is sent from here.
            self.empty_submit.emit()
            return

        parts = []
        images = []
        budget = budget_for_model()
        for path in self._attachments:
            if _is_image_file(path):
                images.append(path)
            else:
                try:
                    content, note = read_text_attachment(path, budget)
                    parts.append(f"[File: {path.name}]\n```\n{content}{note}\n```")
                except Exception as e:
                    parts.append(f"[File: {path.name} — error reading: {e}]")

        if text:
            parts.append(text)

        self._edit.setPlainText("")
        self._attachments.clear()
        self._clear_chips()

        self.message_sent.emit("\n\n".join(parts), images)
