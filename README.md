# SolarEdge Monitoring

[![Lint](https://github.com/centraluniverse/semonitor/actions/workflows/lint.yaml/badge.svg)](https://github.com/centraluniverse/semonitor/actions/workflows/lint.yaml)
[![Tests](https://github.com/centraluniverse/semonitor/actions/workflows/build.yaml/badge.svg)](https://github.com/centraluniverse/semonitor/actions/workflows/build.yaml)
[![Mutation](https://github.com/centraluniverse/semonitor/actions/workflows/mutation.yaml/badge.svg)](https://github.com/centraluniverse/semonitor/actions/workflows/mutation.yaml)
[![Build](https://github.com/centraluniverse/semonitor/actions/workflows/build.yaml/badge.svg)](https://github.com/centraluniverse/semonitor/actions/workflows/build.yaml)


This project enables monitoring the performance data of SolarEdge inverters and
optimizers. SolarEdge supports the open SunSpec Alliance logging protocols,
however this data is only accessible via an RS485 interface on the inverter and
does not include module level (optimizer) data. SolarEdge publishes an API that
allows access to their portal, however this also does not include module level
data.


**! ! ! ! ! ! ! ! ! ! ! ! November 2026 update ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! !**

The ethernet (network) modes that were kept in September 2025 are now gone as
well. Inverters with up to date firmware talk to the SolarEdge portal using TLS,
which cannot be intercepted, so there is nothing left for these modes to capture
or answer.

Still supported are RS232 (active) and RS485 (active and passive), plus reading
a recorded file or `stdin`.


**! ! ! ! ! ! ! ! ! ! ! ! September 2025 update ! ! ! ! ! ! ! ! ! ! ! ! ! ! !**

Support for the SolarEdge homegrown encryption has been removed, as has the
local DHCP/DNS server. Ethernet active and passive modes are still supported
assuming that the inverter has old firmware that does not do encryption and it
is not communicating with the actual SolarEdge server.


**! ! ! ! ! ! ! ! ! ! ! ! September 2023 update ! ! ! ! ! ! ! ! ! ! ! ! ! ! !**

When this project was started ten years ago, SolarEdge inverters communicated
with their monitoring server using a proprietary data format that was sent in
the clear. It was possible to reverse engineer most of the messages in order
to obtain the optimizer level data which was not otherwise available. The same
data was also available on the RS232 and RS485 interfaces which were provided
on their inverters. A few years later, SolarEdge implemented a homegrown
encryption algorithm for the communications to their monitoring server, which
prevented access for a while until an effort by a number of contributors to
this project was successful in figuring out the algorithm which got it working
again.

In the years since then, SolarEdge has introduced new products which no longer
support the RS232 interface, and they have dropped their encryption algorithm
and are now using the far more secure and mainstream SSL/TLS encryption method,
which in practice cannot be reverse engineered this way. This means that if you
have a newer inverter or if the firmware in your older inverter is up to date,
the only way to access performance data is going to be via the RS485 interface.

Also, please note that this software is made available here without any
expectation of support. If you use it and have a problem that you can't solve,
you can open an issue, however there may not be a response, given the relatively
small number of contributors and the fact that SolarEdge does not support this
project in any way. Contributors are only familiar with the particular SolarEdge
equipment that they personally own and are not motivated to maintain the software
beyond their particular needs.


**! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! ! !**


## How it works

SolarEdge inverter monitoring data can be accessed by either of 2 hardware
interfaces - RS232 or RS485. Data can be parsed by semonitor either in an
active mode, where semonitor interacts with the inverter directly, or in a
passive mode where the data that is being exchanged on the bus is monitored.

```text
interface    modes
---------    -----
RS232        active
RS485        active, passive
```


### Access modes


#### RS485 active

The server running `semonitor` is connected to one or more inverters through
a serial port with an RS485 adapter. All inverters must be configured as RS485
slaves and `semonitor` functions as the RS485 master. The inverter serial
numbers are specified to `semonitor` using the `-s` option and the `-m`
option specifies master mode. There cannot be another master device on the RS485
bus.


#### RS485 passive

The server running `semonitor` is connected to one or more inverters through
a serial port with an RS485 adapter. Some other device such as an inverter or a
SolarEdge Control and Communication Gateway functions as the RS485 master and
`semonitor` just monitors the data on the bus. Depending on capability of the
hardware running `semonitor`, there may be issues with it being able to keep
up with the data rate so there may be lost or corrupted data.


#### RS232 active

RS232 is a point-to-point interface so only active mode is meaningful. While it
is technically possible to capture RS232 traffic into a file and process the
file using `semonitor`, that is out of scope of this discussion.

Specified commands may be sent to the inverter from `semonitor` using the
`-c` option over either of the 2 hardware interfaces, but there are certain
commands that the inverter will only accept when coming from the RS232
interface. If an inverter is in encrypted mode, commands to get the encryption
key or to place the inverter in unencrypted mode must be sent over RS232.


### Hardware configurations


#### RS485 Active

```text
inverter ---
            |
            |
            |     semonitor
inverter -------- server
            |
            |
            |
inverter ---
```


#### RS485 Passive

```text
                  RS485
inverter -------- master
            |
            |
            |     semonitor
inverter -------- server
            |
            |
            |
inverter ---
```


### RS232 active

```text
                  semonitor
inverter -------- server

```


## Installation

Install semonitor, with all of its programs, system-wide

```sh
sudo pip install --prefix=/usr/local .
```

The programs end up in `/usr/local/bin`, which is where the systemd service
expects them. Without `--prefix`, the location depends on the system: pip may
refuse to touch a distribution-managed Python (PEP 668), or install into
`~/.local` when not run as root.

Additional programs can be installed as, for example

```sh
sudo pip install --prefix=/usr/local ".[influx]"
```

for `se2influx`. To install everything, use

```sh
sudo pip install --prefix=/usr/local ".[all]"
```


### Running as a service

To run semonitor as a service on systemd, copy the unit and its configuration,
set up the configuration in `/etc/default/semonitor`, and enable the service

```sh
sudo cp packaging/systemd/semonitor.service /etc/systemd/system/
sudo cp packaging/systemd/semonitor.default /etc/default/semonitor
sudoedit /etc/default/semonitor
sudo systemctl enable --now semonitor.service
```

The configuration has these variables

```sh
INVERTERS=7f101234,7f105678
DEVICE=/dev/ttyUSB0
OPTIONS="-v -t 4 -m -n default"
```

* `INVERTERS` is the comma separated list of the serial numbers of the
  inverters. It has no default and must be set.
* `DEVICE` is the serial port the inverters are connected to.
* `OPTIONS` are the options of `semonitor`, such as the type of the serial port
  (`-t 4` for RS485, `-t 2` for RS232) and whether semonitor is the master of
  the bus (`-m`). Passive monitoring of an RS485 bus is `-t 4` without `-m`.

The service starts once the time is synchronized, as the inverter's clock is
set from it. It writes the data into `/var/lib/semonitor`, one JSON file for
every start, and keeps the current state of the inverters and optimizers in
`solar.json` there. With `-n` semonitor exits once a day, and `Restart=always`
starts it again for the next one.


## How to use it

This describes how to use the programs.

`semonitor` is a program that implements a subset of the SolarEdge protocol.
It can be used to parse the performance data that has been previously captured
to a file, or it can interact directly with a SolarEdge inverter over the RS232
or RS485 interface. Performance data is output to a file in JSON format.

`seprint` prints a subset of data in human readable form from a file
containing JSON performance data.

`se2state` follows a file containing JSON performance data and outputs a
JSON file that contains the current state of the inverter and optimizer values.

`se2csv` reads a file containing JSON performance data and outputs a
separate comma-delimited file for each device type (e.g. inverter, optimizer,
battery) encountered that is suitable for input to a spreadsheet.

`se2hass` reads a file containing JSON performance data and pushes it to a
Home Assistant webhook. It announces itself on the local network with mDNS, so
that Home Assistant can find it and pair with it.

`se2graphite` reads a file containing JSON performance data and sends it to a
graphite server's "pickle listener" port, with multiple metrics per
transmission. With `-e` it sends it to the "text listener" port instead, one
metric at a time.


### JSON format

semonitor writes one JSON object per line (JSON Lines) for every message
that carries performance data, with the keys sorted. Every line has the
sections `events`, `inverters` and `optimizers`, which are empty (`{}`) when
there is nothing to report, and devices that are not (fully) decoded get a
section of their own, such as `meters_0x0022` or `Unknown_device_0x0017`. How
the devices are nested in those sections is described in
[README.ParseDevice.md](README.ParseDevice.md#the-json-lines-of-semonitor).


Every line is standard JSON (RFC 8259). A value that the inverter does not
report is `null`: the firmware sends the lowest float (-3.4028235e+38) for
it, which semonitor writes as `null`, as it is not a measurement.


### semonitor

SolarEdge inverter performance monitoring using the SolarEdge protocol.


#### Usage

```sh
    semonitor [options] [datasource]
```


#### Arguments

```text
    datasource       Input filename or serial port.

                     If no data source is specified, the program reads from
                     stdin.

                     If a file name is specified, the program processes the
                     data in that file and terminates, unless the -f option
                     is specified, in which case it waits for further data
                     to be written to the file.

                     If the data source corresponds to a serial port,
                     send commands to and process the data from that port.
```


#### Options

```text
    -a, --append         append to existing output files
    -b, --baudrate baud  baud rate for serial data source (default: 115200)
    -c, --commands cmd[/cmd/...]
                         send the specified command functions
    -d, --logfile file   where to send debug messages (stderr|syslog|filename)
                         (default: stderr)
    -f, --follow         wait for appended data as the input file grows
                         (as in tail -f)
    -m, --master         function as an RS485 master
    -n, --nadir HH:MM|default|event
                         exit once a day at the nadir, when the sun is lowest,
                         or when the inverter sends its end-of-day event
    -o, --outfile file   write performance data to the specified file in
                         JSON format (default: stdout)
                         __date__ and __time__ are replaced with the
                         current date and time, also in folders __date__/o.json
    -P, --rated-power [ID=]W[:OW],...
                         rated power in watts of the inverters[:optimizers],
                         see below
    -r, --record recfile file to record all incoming and outgoing messages to
                         (supports __date__ and __time__)
    -R, --repair level   repair a frame with one bit wrong, or a damaged length,
                         when that is the only fault: crc (a bit of the
                         checksum), data (a bit of the header or data, which
                         implies crc) or length (a length field). A
                         frame that looks repairable is always logged, with the
                         level that repairs it; -R repairs it, and each repair
                         is logged as a warning. A repaired frame with
                         values out of range is rejected. Repeatable (default: no
                         repair). A 3 bit error can look like a 1 bit error in
                         the data, so it is logged as repairable, and with -R
                         data repaired wrongly: about N / 32768 of random 3 bit
                         errors, N being the covered bits (2% at 72 data bytes,
                         12.6% at 504). A length is repaired only when exactly
                         one length gives a checksum (with at most one bit
                         wrong), and not when two do. A frame after the first
                         of a telegram is repaired the same way, but only when
                         the first frame was valid or repaired. On a serial
                         port the bytes of the longest length are waited for
                         until the line is quiet for 3.5 character times. A
                         wrong length can still fit by chance, about
                         (8N + 16) / 65536 of random damage, N being the data
                         bytes of the length; the value limits reject it if its
                         values are out of range. At the end of a run the
                         counts of rejected and repaired messages, and of
                         frames with values out of range, are logged.
    -s, --slave inv[,inv,...]
                         comma delimited list of SolarEdge slave inverter IDs
    -S, --strict         drop frames with values out of range, see below
                         (default: log an error and pass on)
    -t, --type 2|4       data source type (2=RS232, 4=RS485)
    -v, --verbose        verbose output
    -x, --xerror         halt on data exception
    -h, --help           show the help message and exit
```


#### Notes

Data may be read from a file containing messages in the raw SolarEdge protocol
such as the parsed output of a packet capture or the output from a previous run
of semonitor. It may also be read in real time from one of the RS232 or
RS485 interfaces on a SolarEdge inverter.

NOTE: This program expects the data to be in SolarEdge format. A pcap file
contains additional data that `semonitor.py` can't interpret. If you wish to
read data from a pcap file, you should filter out the SolarEdge data using a
utility such as tshark:
`tshark -r infile.pcap -T fields -e data | xxd -r -p | ./se.sh semonitor -`

The `-n` option makes `semonitor` exit with status 0 once a day, so the
output file can be closed and a new one started for the next day. Give a local
time, `default` (01:40), or `event`: the program then exits as soon as the
inverter sends its end-of-day event, after that data has been written. The
exit is intended to be paired with a restarting supervisor, such as systemd
with `Restart=always` or a docker restart policy, which starts `semonitor`
again for the next day. Use `__date__` in the `-o` and `-r`
names to get a new file for each day.

Debug messages are sent to the system log, unless the `-d` option is specified.
If an error occurs while processing data, the program will log a message and
continue unless the `-x` option is specified.

The level of debug messaging is controlled using the `-v` option, which may be
specified up to 4 times:

```text
    -v      log input parameters and file operations
    -vv     log incoming and outgoing messages
    -vvv    log the parsed data of incoming and outgoing messages
    -vvvv   log the raw data of incoming and outgoing messages
```

Messages logged at the `-vv` level and above contain the device or file sending
or receiving the message, the direction it was sent, the message size, and a
sequence number. Separate sequences are kept for incoming and outgoing messages.

The `-t` option is used to specify the data source type for non-file input. If
the data source is a serial port, the `-t` option must be included with either
the values 2 or 4 to specify whether it is connected to the RS232 or RS485 port.

The `-c`, `-m`, and `-s` options are not valid if input is from a file or
`stdin`.

The `-P` option gives the rated AC power of the inverters in watts, which
narrows the value limits to 1.1 times that power. For a single phase inverter
this covers Pac, Pmax, Eday, the average power (Eac / Interval) and Iac (at
183 V, the lowest grid voltage); for a three phase inverter Eday, the average
power and the apparent power (the sum of Vac * Iac over the phases). So
`-P 5000` puts a Pac above 5500 W out of range for every inverter, and
`-P 71234CBA=3000:370,74321CBA=12500:440,5000:500` sets it per inverter ID,
with the bare entry for all others. The optional `:OW` is the rated power of
one optimizer and only narrows its Eday. As the data does not say which
inverter an optimizer belongs to, the largest one applies to all, 500 W here.

> **Note:** Do not give a unit with a backup output a rated power, its
> motor-start current exceeds the narrowed Iac limit.

Frames with values out of range are logged, and with `-S` dropped. With
`-r NAME.EXT`, dropped frames also go to `NAME.rej.EXT` (`FILE.rej` without an
extension), which replays as any recording. As the RS485 master (`-m`), a
dropped frame is NACKed so the inverter sends it again; after 3 NACKs to an
inverter its next dropped frame is ACKed, so the inverter moves on.

The `-m` option is only valid if a serial port is specified, and one or more
inverter IDs must be specified with the `-s` option. If this option is
specified, there cannot be another master device on the RS485 bus.
`semonitor` will repeatedly send commands to the specified inverters to
request performance data.

The `-c` option may be specified for a serial device. The option specifies one
or more SolarEdge protocol command functions separated by a "/". Each command
function consists of a hex function code followed by zero or more comma
separated hex parameters. Each parameter must begin with one of the letters "B",
"H", or "L" to designate the length of the parameter:

```text
    B = 8 bits
    H = 16 bits
    L = 32 bits
```

All function codes and parameters must be hexadecimal numbers, without the
leading "0x". Exactly one inverter ID must be specified with the `-s` option.
After each command is sent, `semonitor` will wait for a response before
sending the next command. When all commands have been sent and responded to, the
program terminates. Responses are sent to output.

Commands initiated by `semonitor` as the result of the `-c` or `-m` options
need to maintain a monotonically increasing sequence number which is used as a
transaction ID. A file named `seseq.dat` will be created to persist the value of
this sequence number across multiple executions of `semonitor`. The file is
created in the directory in the `STATE_DIRECTORY` environment variable, which
systemd sets for a service with `StateDirectory=` (`/var/lib/semonitor` for
`semonitor.service`) and the container image sets to its volume. Without it,
the file is created in `semonitor` in `XDG_STATE_HOME`, which is
`~/.local/state` by default.


#### Examples

```sh
    semonitor -o yyyymmdd.json yyyymmdd.dat
```

Read from SE data file `yyyymmdd.dat` and write data to the JSON file
`yyyymmdd.json`.

```sh
    semonitor -o yyyymmdd.json -m -s 7f101234,7f105678 -t 4 COM4
```

Function as an RS485 master to request data from the inverters `7f101234` and
`7f105678` using RS485 serial port COM4.

```sh
    semonitor -c 0012,H0329 -s 7f101234 -t 2 /dev/ttyUSB0
```

Send a command to the inverter `7f101234` to request the value of parameter
`0x0329` using RS232 serial port /dev/ttyUSB0. Display the messages on stdout.

```sh
    semonitor -c 0011,H329,L0/0030,H01f4,L0 -s 7f101234 -t 2 /dev/ttyUSB0
```

Send commands to the inverter `7f101234` to set the value of parameter `0x0329`
to `0`, followed by a command to reset the inverter using RS232 serial port
`/dev/ttyUSB0`. Display the debug messages on stdout.


### seextract.py

This program was intended to extract the TCP stream containing the SolarEdge
data from a PCAP file. Because it had issues and there are a number of open
source utilities that perform that function it was removed from the project.

* tshark - <https://www.wireshark.org/docs/man-pages/tshark.html>
* PcapSplitter - <https://github.com/seladb/PcapPlusPlus/tree/master/Examples/PcapSplitter>
* tcpflow - <https://github.com/simsong/tcpflow>
* SplitCap - <https://www.netresec.com/?page=SplitCap>


### se2state

Maintain a JSON file containing the current state of SolarEdge inverters and
optimizers.


#### Usage

```sh
    se2state options [inFile]
```


#### Arguments

```text
    inFile          File containing performance data in JSON format. (default:
                    stdin)
                    The program will follow (wait for new data to be written to)
                    the file.
```


#### Options

```text
    -s, --slave inverter[,inverter...]
                    Initialize the state file using the specified SolarEdge
                    slave inverter IDs rather than using an existing one.
    -S, --state-file stateFile
                    File containing the current (last read) data values for
                    each inverter and optimizer values from the input file. It
                    will be overwritten every time that new data is read.
    -h, --help      show the help message and exit
```


#### Examples

Passively read the RS485 bus from the serial port /dev/ttyUSB0. Send performance
data to the file yyyymmdd.json and also maintain the file solar.json with the
current state.

```sh
    semonitor -t 4 /dev/ttyUSB0 | tee yyyymmdd.json | se2state -S solar.json
```


### seprint

Print a subset of data from a file containing JSON performance data.


#### Usage

```sh
    seprint [inFile]
```


#### Arguments

```text
    inFile          File containing JSON performance data from
                    an inverter output from semonitor. (default: stdin)
```


#### Options

```text
    -h, --help      show the help message and exit
```


#### Examples

```sh
    seprint yyyymmdd.json
```


### se2csv

Convert SolarEdge inverter performance monitoring data from JSON to CSV.


#### Usage

```sh
    se2csv options [inFile]
```


#### Arguments

```text
    inFile          File containing performance data in JSON format. (default:
                    stdin)
```


#### Options

```text
    -a, --append    append to inverter and optimizer files
    -F, --delimiter delim
                    csv file delimiter (default: ",")
    -L, --headers   write column headers to csv files
    -P, --prefix csvPrefix
                    prefix for all csv filenames
    -i invFile      deprecated - use -P instead
    -o optFile      deprecated - use -P instead
    -e              deprecated - use -P instead
    -h, --help      show the help message and exit
```


#### Examples

```sh
    se2csv -P yyyymmdd -L yyyymmdd.json
```

Read from SE data file `yyyymmdd.json` and write CSV data with headers, for each
device type encountered (e.g. optimizers, inverters, batteries), to files called
`yyyymmdd."deviceType".csv`


### se2hass

Push the JSON performance data of semonitor to a Home Assistant webhook.
`se2hass` announces itself with mDNS as `_semonitor._tcp`, and has a small HTTP
API, `POST /pair`, with which Home Assistant hands over the address of its
webhook. Once paired, every line that is read is sent to that webhook.

The contract with the Home Assistant integration is not final: the pairing
request and the mDNS record may still change.

`se2hass` needs the `hass` extra, which brings in the `zeroconf` and `ifaddr`
packages:

```sh
    pip install 'semonitor[hass]'
```


#### Usage

```sh
    se2hass [options] [inFile]
```


#### Arguments

```text
    inFile          File containing performance data in JSON format. (default:
                    stdin)
```


#### Options

```text
    -i, --interface address
                    Address to listen on for the pairing requests, and to
                    announce. (default: all interfaces)
    -p, --port port
                    Port to listen on, 0 for any free one. (default: 22222)
    -S, --state-file file
                    File that keeps the pairing and the pairing code.
                    (default: /var/lib/semonitor/se2hass.json)
    -C, --cert file
                    Certificate (PEM) to serve the pairing API with HTTPS.
                    Without it, the API uses plain HTTP.
    -k, --key file  Private key (PEM) of the certificate. Needs --cert.
    -I, --insecure  Do not verify the certificate of Home Assistant. (default:
                    off)
    -H, --hostname name
                    Name of this host in mDNS, only the name, like `solar`,
                    never a domain name. `.local` is added. (default: what
                    `hostname` prints)
    -v, --verbose   Show debug messages. The default is to show messages from
                    INFO on.
    -h, --help      Show the help.
```

The certificate of Home Assistant is checked with the certificates of the
system, which is enough for one from a public authority such as Let's Encrypt.

The `semonitor` output is read from stdin, or from `inFile`, and is not changed
in any way. A line that is not JSON is logged with its number and skipped.

An event, such as a fault, is sent as it is read: `se2hass` does not set it to
zero afterwards. The receiver has to do that.

When a push to Home Assistant fails, or Home Assistant does not answer with a
`2xx`, `se2hass` logs a warning and drops the lines for 60 seconds, before it
tries again. Because of that, reading the input never blocks, and so neither
does `semonitor`.

Home Assistant answers `200` for a webhook it does not know, so a stale
pairing cannot be detected. Pair again to recover.


#### Pairing

The first time it starts, `se2hass` generates a pairing code, ten characters
shown as `XXXXX-XXXXX`, from letters and digits that are hard to mix up. It is
written to the log at every start, at INFO level, and is kept in the state file
with the pairing, so it survives restarts. The code is never sent over mDNS.

Home Assistant pairs by posting a JSON object to `/pair`:

```json
{"hass_url": "https://hass.example:8123", "webhook_id": "abc123", "code": "XXXXX-XXXXX"}
```

`hass_url` has to be an `http` or `https` URL and `webhook_id` can only have
letters, digits, `-` and `_`. The case of the code does not matter, and `-` and
spaces in it are ignored. Pairing again with the code replaces the pairing.

| Code | Meaning |
| ---- | ------- |
| 200 | Paired. The answer is `{"status": "paired"}`. |
| 400 | The body is not a JSON object, or `hass_url` or `webhook_id` is not valid. |
| 401 | The `code` is missing. |
| 403 | The `code` is wrong. |
| 404 | Not `POST /pair`. |
| 411 | No `Content-Length`. |
| 413 | The body is larger than 4 KiB. |
| 429 | Too many wrong codes. Try again after the `Retry-After` seconds. |

After 5 wrong codes in a row, `/pair` answers `429` for 60 seconds, for every
client. A right code starts the count again.

To get a new code, stop `se2hass` and delete the state file. This also drops
the pairing, so Home Assistant has to pair again.

> **Warning**: Over plain HTTP the code is sent in the clear, and so can be
> read by anyone on the network who can see the traffic, who can then point the
> webhook somewhere else. `se2hass` warns about it at the start. Use `--cert`
> and `--key` to serve the API with HTTPS. The webhook of Home Assistant is
> pushed to over the `hass_url` that was given, so use an `https` one for
> that, too.

The state file is only readable by its owner, as it holds the webhook.


#### Examples

```sh
    semonitor -t 4 /dev/ttyUSB0 | tee yyyymmdd.json | se2hass
```

Passively read the RS485 bus from the serial port `/dev/ttyUSB0`, write the
performance data to the file `yyyymmdd.json`, and push it to Home Assistant.

```sh
    semonitor -t 4 /dev/ttyUSB0 | se2hass --cert hass.pem --key hass.key
```

The same, with the pairing API served over HTTPS.

```sh
    semonitor -t 4 /dev/ttyUSB0 | se2hass -i 192.168.1.10 -H solar
```

The same, listening on one address only, and announced as `solar.local`.


### se2graphite

Send SolarEdge performance monitoring data from JSON to a graphite pickle
listener port, or with `-e`, to a graphite text listener port.


#### Usage

```sh
    se2graphite options [inFile]
```


#### Arguments

```text
    inFile          File containing performance data in JSON format. (default: stdin)
```


#### Options

```text
    -P, --prefix prefix
                    prefix for the names of the metrics sent to graphite
    -H, --host host the host url or IP address of the graphite server
                    (default: "localhost")
    -p, --port port the port number of the graphite / carbon listener port
                    (default: 2004, or 2003 with -e)
    -e, --text      send the metrics to the text listener port, one metric at
                    a time, instead of the pickle listener port
    -f, --follow    follow (wait for new data to be written to) the JSON inFile
    -h, --help      show the help message and exit
```

Older versions took the host with `-h`. `-h` is now help, so use `-H` for the
host in scripts too.


#### Examples

```sh
    se2graphite -P "semonitor" yyyymmdd.json
```

Send all numeric metric data for each device encountered in `yyyymmdd.json` to
the graphite server whose "pickle" port is listening on "localhost:2004".

Each JSON line from the file is batched up into a pickled list of metrics,
so many metrics may be sent at the same time. There is a short delay (default
0.2 sec) between each transmission.

When running "in production" this delay usually seems to be adequate, but when a
large JSON file with many metrics which graphite hasn't seen before is sent to
graphite, the server may be swamped, and some metrics may be dropped. Any of:

* just rerun `se2graphite` again, or
* temporarily adjust the delay to say 5.0 secs, or
* even use `se2graphite` once,

any of which should allow the graphite server enough time to create new whisper
files, before the next batch of metrics from the next line in the JSON file
arrives.

In graphite / whisper all metric names will begin with "semonitor."

```sh
    se2graphite -e -P "semonitor" yyyymmdd.json
```

Send all numeric metric data for each device encountered in `yyyymmdd.json` to
the graphite server whose "text" port is listening on "localhost:2003".

Metrics are sent one value at a time, with a short delay (default 0.1 sec)
between each transmission.

If the `-f` option had been included, `se2graphite` would follow (wait for new
JSON lines to be written to) the inFile (`yyyymmdd.json`) until interrupted
(Ctrl-C) or otherwise killed.


### se2file

Write the output of semonitor, unprocessed, to JSON files named after the day
and hour in which each message was received.


#### Usage

```sh
    se2file options [inFile]
```


#### Arguments

```text
    inFile          File containing performance data in JSON format (default:
                    stdin)
```


#### Options

```text
    -B, --basedir baseDir
                    base directory to put the files into (required)
    -P, --prefix prefix
                    prefix for all JSON filenames (default: solardata_)
    -D, --daily     store daily files (YYYY-MM-DD) instead of hourly files
                    (YYYY-MM-DD-hh); results in larger files
    -l, --linger seconds
                    close the open output files after this many seconds without
                    new data, and wait for more data (default: 120)
    -M, --make-daily-dir
                    create a directory per day (YYYY-MM-DD) for the files;
                    otherwise all files go into the base directory
    -w, --wait      wait forever for data on stdin, e.g. for a live semonitor
    -v, --verbose   turn on very verbose debug messages
    -h, --help      show the help message and exit
```


#### Examples

```sh
    semonitor -t 4 /dev/ttyUSB0 | se2file -B /var/lib/semonitor -w
```


### se2influx

Read semonitor output and write it to an InfluxDB, and optionally a log file.


#### Usage

```sh
    se2influx [options]
```


#### Options

```text
    -H, --host HOST         hostname to connect to InfluxDB (default: localhost)
    -p, --port PORT         port to connect to InfluxDB (default: 8086)
    -u, --username USER     username to connect as (default: root)
    -W, --password PASSWORD password of the user (default: none)
    -h, --help              show the help message and exit
```

The other options are long only, for example `--database`, `--ssl` and
`--queue_size`. `se2influx --help` lists all of them.


### se2mqtt

Publish SolarEdge performance data to a Mosquitto MQTT broker. Every line of
the JSON input is published as the state so far.


#### Usage

```sh
    se2mqtt options [inFile]
```


#### Arguments

```text
    inFile          File containing performance data in JSON format. (default:
                    stdin)
```


#### Options

All of these are required.

```text
    -j, --client-id clientID
                    Mosquitto client ID
    -u, --username user
                    Mosquitto client user ID
    -W, --password password
                    Mosquitto client password
    -H, --host server
                    Mosquitto server (DNS or IP address)
    -T, --topic topic
                    Mosquitto MQTT topic to publish to
    -h, --help      show the help message and exit
```


#### Examples

```sh
    semonitor -t 4 /dev/ttyUSB0 | se2mqtt -j solaredge -u solaredge \
      -W s0lar3dg3 -H mosquitto.domain.local -T /ha/value/solaredge
```


### debug2hex

Convert a debug log made by `semonitor` with the `-vvvv` option back into the
binary data it logged.


#### Usage

```sh
    debug2hex logFile [dataFile]
```


#### Arguments

```text
    logFile         file containing semonitor debug output created with the
                    -vvvv option
    dataFile        file to write the binary data to (default: stdout)
```


#### Options

```text
    -h, --help      show the help message and exit
```


#### Examples

```sh
    debug2hex debug.log data.bin
```


## Development

To develop on semonitor, set up the virtualenv and git hook, and lint all
files, in one go:

```sh
    ./pre-commit.sh
```

Lint all files again, without the set up:

```sh
    .venv/bin/pre-commit run --all-files
```

Fix spelling mistakes interactively:

```sh
    .venv/bin/pre-commit run --hook-stage manual codespell-fix --all-files
```

Create a branch:

```sh
    git switch -c <title>
```

For an existing issue, the title could be the issue number.

Then commit and open a pull request!


## Testing

There are two kinds of tests, which both run in the pipeline:

* `test/test.sh` replays the recordings in `test/rec/` and compares the
  output with the golden data in `test/`. Never change or regenerate the
  golden data to make a test pass, a change of the output is a deliberate
  change of the golden data. This is our 'quick integration test'. To use a
  pre-existing `VENV` instead of the hosts `python3`

  ```sh
  VENV=.venv ./test/test.sh
  ```

* `tests/` holds the [pytest][pytest] tests, which will try to do broad
  (unit)testing of all tools and also measures the coverage.

To run tests, use the wrapper script `run-tests.sh` which will pass any supplied
arguments to `pytest`.

```sh
./run-tests.sh
...
./run-tests.sh -k 'time' --exitfirst
```


### Manual End-to-End Testing

While automatic testing is quite useful, there's a lot of overhead in setting up
every kind of automatic test. And then there's always the interpretation of the
data, sometimes visually. To that end, this section describes some manual tests
that can be performed as well.


#### Manual testing using serial port emulation

A recording can also be read through a serial port, without an inverter, to try
`semonitor.py` the way it runs in production. `socat` can make a pseudo
terminal for this. `semonitor.py` only accepts a port that the operating system
lists as a serial port, which are the names that start with `/dev/ttyS`,
`/dev/ttyUSB` or `/dev/ttyACM`, so the pseudo terminal has to be linked under
such a name in `/dev`, which needs root. Use a name that no real port has, such
as `/dev/ttySE0`:

```sh
    socat -u 'SYSTEM:sleep 5; cat recording.rec; sleep 10' \
        pty,raw,echo=0,link=/dev/ttySE0
```

Start `semonitor.py -t 4 /dev/ttySE0` within those 5 seconds. Data that arrives
before the port is opened is thrown away, and so is data that has not been read
yet when `socat` ends, so the last `sleep` has to be long enough for all of it
to be read.

> **Note:** socat may require root, run with `sudo`, `su` or as _root_.


#### Service simulation

All services run via containers below, run with unauthenticated access, and
offer web UIs for inspecting the incoming telemetry.


##### MQTT Broker (port 1883, no auth) + MQTT Explorer Web UI (<http://localhost:4000>)

```sh
docker run -it --rm --name se-mqtt -p 1883:1883 \
  docker.io/library/eclipse-mosquitto:2 mosquitto -c /mosquitto-no-auth.conf
```

```sh
docker run -it --rm --name se-mqtt-ui \
  --add-host=host.docker.internal:host-gateway \
  --publish 4000:4000 docker.io/smeagolworms4/mqtt-explorer
```

On the MQTT explorer connect then to `mqtt://host.docker.internal:1883`.


##### Graphite (Carbon TCP port 2003) + Built-in Graphite Web UI (<http://localhost:8080>)

```sh
docker run -it --rm --name se-graphite \
  --publish 2003:2003 --publish 8080:80 \
  docker.io/graphiteapp/graphite-statsd
```


##### InfluxDB 1.8 (port 8086, no auth) + Chronograf Web UI (<http://localhost:8888>)

```sh
docker run -it --rm --name se-influxdb \
  --env INFLUXDB_DB=solaredge \
  --env INFLUXDB_HTTP_AUTH_ENABLED=false \
  --publish 8086:8086 \
  docker.io/library/influxdb:1.8
```

```sh
docker run -it --rm --name se-influx-ui \
  --add-host=host.docker.internal:host-gateway \
  --publish 8888:8888 docker.io/library/chronograf:1.10 \
  --influxdb-url=http://host.docker.internal:8086
```

> **Note**: `influxdb:1.8` + `chronograf` avoids InfluxDB 2.x's mandatory
> interactive setup and token generation while matching the InfluxDB
> v1 write API.


##### Fan Out `semonitor` JSON via `pee`

Use `pee` to pipe `stdout` concurrently to run multiple outputs simultaneously.

```sh
semonitor <your-semonitor-args> | pee \
  "se2mqtt -j solaredge -u dummy -W dummy -H localhost -T /ha/value/solaredge" \
  "se2graphite -e -H localhost -P solaredge" \
  "se2influx -H localhost -p 8086 --database solaredge" \
  "se2state -s <inverter-serials> -S /tmp/solar.json" \
  "cat"
```

* **Live terminal output:** `"cat"` mirrors the JSON stream to your console;
  remove `"cat"` to run quietly.
* **Dummy credentials:** Even with anonymous access enabled on Mosquitto,
  `se2mqtt` requires all of its options, so `-u` and `-W` have to be given.
  `se2influx` defaults to the user `root` and no password.
* **State file:** `se2state` needs `-S` to know where to keep its state, and
  `-s` with the serial numbers of the inverters the first time, to create it.
* **Options:** every tool answers `-h` and `--help`, and lists its options
  there. Long options start with two dashes (`--host`); each section above
  gives the short and long form of every option.


#### Inspect Data & Clean Up

* **MQTT:** Open `http://localhost:4000`, enter host `host.docker.internal`
  (port `1883`, no username/password), and click **Connect**.
* **Graphite:** Open `http://localhost:8080` and expand `Metrics -> solaredge`
  in the left tree.
* **InfluxDB:** Open `http://localhost:8888` and go to **Explore** to query
  the `solaredge` database.

Stop and wipe all containers when finished:

```sh
docker stop se-mqtt se-mqtt-ui se-graphite se-influxdb se-influx-ui
```


[pytest]: https://docs.pytest.org/
