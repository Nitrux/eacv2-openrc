CXX ?= c++
CXXFLAGS ?= -O2 -g
PREFIX ?= /usr
SYSCONFDIR ?= /etc

ifneq (,$(filter x86_64 amd64,$(shell uname -m)))
override CXXFLAGS += -march=x86-64-v3
endif

.PHONY: all check install uninstall clean
all: build/eacv2-openrc-activate

build/eacv2-openrc-activate: src/activate.cpp
	mkdir -p build
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) -std=c++17 -Wall -Wextra -Wpedantic $< $(LDFLAGS) -o $@

check: all
	python3 -m unittest discover -s tests -p 'test_*.py' -v

install: all
	install -D -m 0755 build/eacv2-openrc-activate "$(DESTDIR)$(PREFIX)/libexec/eacv2-openrc-activate"
	install -D -m 0755 etc/init.d/easyanticheat_eos "$(DESTDIR)$(SYSCONFDIR)/init.d/easyanticheat_eos"
	install -D -m 0644 etc/conf.d/easyanticheat_eos "$(DESTDIR)$(SYSCONFDIR)/conf.d/easyanticheat_eos"

uninstall:
	rm -f "$(DESTDIR)$(PREFIX)/libexec/eacv2-openrc-activate"
	rm -f "$(DESTDIR)$(SYSCONFDIR)/init.d/easyanticheat_eos" "$(DESTDIR)$(SYSCONFDIR)/conf.d/easyanticheat_eos"

clean:
	rm -rf build
