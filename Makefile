# Install / uninstall jfremote.
#
#   make install                  # to /usr/local (needs root), with a virtualenv for the Python packages
#   make install PREFIX=~/.local  # for your user only, no root
#   make install VENV=0           # no virtualenv: the launcher uses the system python3
#   make uninstall                # same PREFIX / DESTDIR as the install
#
# Your files are never touched: ~/.config/jfremote (config.ini, menu.json) and
# ~/.local/share/jfremote (paired phones, certificate) stay after `make uninstall`.

PREFIX  ?= /usr/local
DESTDIR ?=
VENV    ?= 1
PYTHON  ?= python3

BINDIR  = $(PREFIX)/bin
APPDIR  = $(PREFIX)/share/jfremote

PY_FILES = jff_ipc.py jfremote.py jfremote_admin.py jfremote_audio.py \
           jfremote_bluetooth.py jfremote_notifications.py jfremote_security.py virtual_input.py \
           virtual_touch.py jff_theme.py phone_screen.py notes_sync.py stream_rate.py

.PHONY: install uninstall

install:
	install -d $(DESTDIR)$(APPDIR) $(DESTDIR)$(BINDIR)
	install -m 644 $(PY_FILES) requirements.txt README.md $(DESTDIR)$(APPDIR)/
	cp -r static scripts $(DESTDIR)$(APPDIR)/
ifeq ($(VENV),1)
	$(PYTHON) -m venv --system-site-packages $(DESTDIR)$(APPDIR)/venv
	$(DESTDIR)$(APPDIR)/venv/bin/pip install -r requirements.txt
endif
	printf '%s\n' \
	  '#!/bin/sh' \
	  'PY=$(APPDIR)/venv/bin/python' \
	  '[ -x "$$PY" ] || PY=$(PYTHON)' \
	  'exec "$$PY" $(APPDIR)/jfremote.py "$$@"' \
	  > $(DESTDIR)$(BINDIR)/jfremote
	chmod 755 $(DESTDIR)$(BINDIR)/jfremote
	@echo "Installed. Run: jfremote   (config: ~/.config/jfremote/config.ini, menu: ~/.config/jfremote/menu.json)"

uninstall:
	rm -f $(DESTDIR)$(BINDIR)/jfremote
	rm -rf $(DESTDIR)$(APPDIR)
	@echo "Removed. ~/.config/jfremote and ~/.local/share/jfremote were left alone."
