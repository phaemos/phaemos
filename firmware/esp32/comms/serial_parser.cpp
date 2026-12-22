// include Arduino.h to get Stream on a .cpp file - the Arduino IDE only injects it
// automatically in .ino files.
#include <Arduino.h>

#include "serial_parser.h"
#include "serial_poll.h"

// the loop itself is in serial_poll.h, where the host test reaches it.
void serialLinkPoll(LinkCore* link, Stream& port, uint32_t nowMs) {
    linkPollPort(link, port, nowMs);
}
