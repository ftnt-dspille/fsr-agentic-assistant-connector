#!/usr/bin/env python3
"""Raise one FortiSIEM incident from a lab collector, for the S1 haystack gate.

Runs ON a FortiSIEM collector that reports to the supervisor the connector reads
(the ssh connector config on the box runs it; see scripts/planted/
siem_incident_needle.json). It writes one Windows-agent Sysmon process-create
event, shaped like a replay-tool template, to the collector's own syslog port.
The collector only accepts senders it knows from the CMDB, and itself is one, so
the event is sent from the collector to 127.0.0.1; a sender the CMDB does not
know is dropped without a log line.

The incident's host is `<host>-<token>.example.com`, so the per-run token reaches
the incident title and host name the connector returns, while the host a question
names (`build-07`) is still a prefix of it. The token never appears in a question.

    siem_lab_plant.py <event> <host> <token> [--count N] [--print]

`event` picks the rule the event satisfies: `sharpldap` raises "HackTool -
SharpLdapWhoami Execution", `adfind` raises "PUA - AdFind Suspicious Execution",
`dsquery` raises "Domain Trust Discovery Via Dsquery".
Python 3.7+ and the standard library only (the collector's own interpreter).

One-time lab setup (nothing below is tracked):
  1. Copy this file to /opt/siem_lab_plant.py on a collector that reports to the
     supervisor the FortiSIEM connector config reads (chmod 755).
  2. On the FortiSOAR box, create an `ssh` connector configuration named
     `fsm-collector-120` (host, port and root credentials of that collector).
  3. Check it: run_remote_command with cmd `python3 /opt/siem_lab_plant.py
     sharpldap <host> <token> --print` returns the line.
The scenario's incident rules (SharpLdapWhoami, AdFind, Dsquery) must be enabled
on the supervisor; a rule that is off raises nothing and the gate reports the
needle as never readable.
"""
from __future__ import annotations

import argparse
import socket
import sys
import time
import uuid

DEST = ("127.0.0.1", 514)
HEADER_IP = "192.0.2.77"        # documentation range: the CMDB maps by the host, not this
DOMAIN = "EXAMPLE"
USER = "svc-planter"

TEMPLATE = (
    "@@iso@@ @@computer@@ @@ip@@ FSM-WUA-WinLog-Sysmon [phCustId]=\"1\" [customer]=\"Super\" "
    "[monitorStatus]=\"Success\" [Locale]=\"en-US\" [MachineGuid]=\"@@guid@@\" [timeZone]=\"@@tz@@\" "
    "[extEventRecvProto]=\"Windows Agent\" [level]=\"Information\" "
    "[xml]=<Event xmlns='http://schemas.microsoft.com/win/2004/08/events/event'><System>"
    "<Provider Name='Microsoft-Windows-Sysmon' Guid='{5770385f-c22a-43e0-bf4c-06f5698ffbd9}'/>"
    "<EventID>1</EventID><Version>5</Version><Level>4</Level><Task>1</Task><Opcode>0</Opcode>"
    "<Keywords>0x8000000000000000</Keywords><TimeCreated SystemTime='@@iso7@@'/>"
    "<EventRecordID>@@record@@</EventRecordID><Correlation/>"
    "<Execution ProcessID='@@pid@@' ThreadID='4828'/><Channel>Microsoft-Windows-Sysmon/Operational</Channel>"
    "<Computer>@@computer@@</Computer><Security UserID='S-1-5-21-111111111-222222222-333333333-1105'/>"
    "</System><EventData><Data Name='UtcTime'>@@ymd@@</Data>"
    "<Data Name='ProcessGuid'>@@procguid@@</Data><Data Name='ProcessId'>@@pid@@</Data>"
    "<Data Name='Image'>@@image@@</Data><Data Name='FileVersion'>@@fileversion@@</Data>"
    "<Data Name='Description'>@@desc@@</Data><Data Name='Product'>@@product@@</Data>"
    "<Data Name='Company'>@@company@@</Data><Data Name='OriginalFileName'>@@orig@@</Data>"
    "<Data Name='CommandLine'>@@cmd@@</Data><Data Name='CurrentDirectory'>@@cwd@@</Data>"
    "<Data Name='User'>@@domain@@\\@@user@@</Data>"
    "<Data Name='LogonGuid'>{8C0F3F9A-5555-67D2-0000-00504F5A0000}</Data><Data Name='LogonId'>0x42a91</Data>"
    "<Data Name='TerminalSessionId'>1</Data><Data Name='IntegrityLevel'>High</Data>"
    "<Data Name='Hashes'>SHA256=@@hash@@</Data>"
    "<Data Name='ParentProcessGuid'>{8C0F3F9A-3333-67D2-0000-00304F5A0000}</Data>"
    "<Data Name='ParentProcessId'>3900</Data><Data Name='ParentImage'>C:\\Windows\\System32\\cmd.exe</Data>"
    "<Data Name='ParentCommandLine'>C:\\Windows\\System32\\cmd.exe</Data></EventData></Event>"
)

EVENTS = {
    "sharpldap": {"record": "21023", "pid": "5312", "procguid": "{8C0F3F9A-F777-67D2-0000-02304F5A0000}",
                  "image": "C:\\Tools\\SharpLdapWhoami.exe", "fileversion": "1.0.0.0",
                  "desc": "SharpLdapWhoami", "product": "SharpLdapWhoami", "company": "SharpLdapWhoami", "cwd": "C:\\Tools\\", "orig": "SharpLdapWhoami.exe",
                  "cmd": "\"C:\\Tools\\SharpLdapWhoami.exe\" /m:ntlm", "hash": "78" * 32},
    "adfind": {"record": "21006", "pid": "4692", "procguid": "{8C0F3F9A-8888-67D2-0000-00804F5A0000}",
               "image": "C:\\Tools\\AdFind.exe", "fileversion": "1.63",
               "desc": "AdFind", "product": "AdFind", "company": "Joeware", "cwd": "C:\\Tools\\", "orig": "AdFind.exe",
               "cmd": "\"C:\\Tools\\AdFind.exe\" -f objectcategory=computer -csv", "hash": "55" * 32},
    "dsquery": {"record": "21029", "pid": "5536", "procguid": "{8C0F3F9A-A555-67D2-0000-02904F5A0000}",
                "image": "C:\\Windows\\System32\\dsquery.exe", "fileversion": "10.0.20348.1",
                "desc": "DSQUERY.EXE", "product": "Microsoft\u00ae Windows\u00ae Operating System",
                "company": "Microsoft Corporation", "orig": "dsquery.exe", "cwd": "C:\\Windows\\System32\\",
                "cmd": "dsquery.exe * forestroot -filter \"(objectClass=trustedDomain)\"", "hash": "A5" * 32},
}


def computer_name(host: str, token: str) -> str:
    """The incident host: the question's host as a prefix, the token after it."""
    return "%s-%s.example.com" % (host, token)


def build_payload(event: str, host: str, token: str, now: float | None = None) -> str:
    """The syslog line for one event. The timestamps use the machine's own UTC
    offset, which is what the supervisor reads them against."""
    if event not in EVENTS:
        raise SystemExit("unknown event %r (one of: %s)" % (event, ", ".join(sorted(EVENTS))))
    now = time.time() if now is None else now
    lt = time.localtime(now)
    tz = time.strftime("%z", lt)
    iso = time.strftime("%Y-%m-%dT%H:%M:%S", lt) + tz
    vals = dict(EVENTS[event])
    vals.update({
        "iso": iso,
        "iso7": time.strftime("%Y-%m-%dT%H:%M:%S", lt) + ".%07d" % int((now % 1) * 1e7) + tz,
        "ymd": time.strftime("%Y-%m-%d %H:%M:%S", lt) + ".%03d" % int((now % 1) * 1000),
        "tz": tz, "computer": computer_name(host, token), "ip": HEADER_IP,
        "guid": str(uuid.uuid4()), "domain": DOMAIN, "user": USER,
    })
    out = TEMPLATE
    for k, v in vals.items():
        out = out.replace("@@%s@@" % k, v)
    return out


def send(payload: str, count: int = 3, dest: tuple[str, int] = DEST, gap: float = 0.3) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for i in range(count):
        sock.sendto(payload.encode("utf-8"), dest)
        if i + 1 < count:
            time.sleep(gap)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("event", choices=sorted(EVENTS))
    ap.add_argument("host")
    ap.add_argument("token")
    ap.add_argument("--count", type=int, default=3, help="datagrams to send (a lost one is not retried)")
    ap.add_argument("--print", dest="show", action="store_true", help="print the line, send nothing")
    a = ap.parse_args(argv)
    line = build_payload(a.event, a.host, a.token)
    if a.show:
        print(line)
        return 0
    send(line, a.count)
    print("sent %d x %d bytes for %s" % (a.count, len(line), computer_name(a.host, a.token)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
