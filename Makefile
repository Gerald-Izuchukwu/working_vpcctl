# vpcctl — quick setup and common tasks. Run on Linux as root (or with sudo).
SUDO := $(shell [ "$$(id -u)" -eq 0 ] || echo sudo)

.PHONY: help deps check demo clean list show

help:
	@echo "make deps    install the Linux tools vpcctl needs (Debian/Ubuntu)"
	@echo "make check   check the Python files compile"
	@echo "make demo    run every scenario from the brief end to end, then clean up"
	@echo "make list    list VPCs            make show   show every VPC in detail"
	@echo "make clean   tear down every VPC (namespaces, bridges, veths, iptables rules)"

deps:
	$(SUDO) apt-get update
	$(SUDO) apt-get install -y iproute2 iptables iputils-ping python3 curl procps

check:
	python3 -m py_compile vpc.py vpc_lib.py colors.py && echo "OK"

demo:
	$(SUDO) ./demo.sh

list:
	$(SUDO) python3 vpc.py list

show:
	$(SUDO) python3 vpc.py show

clean:
	$(SUDO) ./cleanup.sh
