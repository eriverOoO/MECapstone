// Card handler: turntable + flip plate (continuous-rotation MG996R) and the align/hold arm
// (positional servo, swept in 1-degree steps like the original TimedCardServo sketch).
// Serial protocol v8, 115200 baud, one command per line.
//
//   PING                                -> READY8 <motor count> ESTOP <0|1>
//   (at power-up / reset, unsolicited)  -> BOOT8 <motor count> ESTOP <0|1>
//   HB                                  host heartbeat, no reply (see Safety)
//   TURN <id> <motor> <dir> <max_ms>    continuous motors (0 table, 1 flip)
//   MOVE <id> <motor> <angle> <step_ms> positional motor (2 align arm), 0..180 deg
//        -> ACK <id> | NAK <id> ARGS|BUSY|TYPE|ESTOP|NOT_HELD|NOT_RELEASED|ARM_BUSY
//        later: DONE <id> <motor> TIMEOUT|STOPPED|REACHED|ESTOP|HOST_LOST <run_ms> [<angle>]
//   STOP <id> / STOP                    ramp that motion / every motion down (normal stop)
//        STOP <id> for a motion that is no longer running -> NAK <id> NOT_RUNNING
//   ESTOP                               software kill: same as the kill switch (latched)
//   LEVEL                               operator confirms the flip plate is flat -> LEVEL 1
//   RESET                               clear the kill latch -> ESTOP 0 | NAK 0 ESTOP_ACTIVE
//   anything else                       -> ERR_UNKNOWN
// Unsolicited: ESTOP 1 when the kill switch or ESTOP command trips, ESTOP 0 after RESET.
//
// Safety
// - Kill switch (mandatory): normally-closed button between KILL_PIN and GND. Pressed, or a
//   broken wire, reads HIGH -> the arm is detached at once, the continuous servos get the
//   neutral (stop) pulse for KILL_NEUTRAL_MS and are then detached (a bare detach would cut the
//   signal mid-pulse, and some servos keep their last command when the signal stops),
//   motions end with DONE ... ESTOP, and all motion commands get NAK ESTOP until the switch
//   is released AND the host sends RESET. The latch is stored in EEPROM, so a reset or power
//   cycle of the board (e.g. reopening the serial port) does not clear it; only RESET does.
//   Use a latching mushroom switch, and wire its second contact in series with the servo
//   supply (UBEC +): REQUIRED, it is the only stop that works when this code hangs or resets.
// - Every TURN stops by itself at <max_ms>, even if the Pi goes silent.
// - Heartbeat: after the first HB line, the host must send some line at least every
//   HOST_TIMEOUT_MS. If it goes quiet (motor_server crashed, Pi hung, USB unplugged) every
//   motion stops normally (ramp down; the arm holds where it is) with DONE ... HOST_LOST.
//   Not latched: the next command works again. Without any HB (e.g. Serial Monitor tests)
//   the watchdog stays off.
// - Interlocks (from the original sketch): the flip plate turns only while the arm holds the
//   card (arm at HOLD_DEG, attached); the table turns only while the arm is known to be up
//   (HOME_DEG) -- after boot or a kill its position is unknown, so send MOVE home first;
//   the arm moves only while table and flip are idle.
// - Flip plate: a flip that did not end normally (kill, host lost, STOP, board reset while it
//   ran) may leave the plate standing. The table then refuses to turn (NAK FLIP_NOT_LEVEL)
//   until a flip ends normally again or the operator sends LEVEL. Kept in EEPROM like the latch.
//   The firmware cannot see the angle: a deliberate partial flip also ends "normally".
// - A flip turn is capped at MAX_FLIP_MS (it holds the card; a wrong calibration must not
//   spin it for a minute).
#include <EEPROM.h>
#include <Servo.h>
#include <stdlib.h>
#include <string.h>

// ----- wiring and calibration -------------------------------------------------------------
constexpr uint8_t MOTOR_COUNT = 3;
constexpr uint8_t TABLE = 0, FLIP = 1, ARM = 2;
constexpr uint8_t PINS[MOTOR_COUNT] = {8, 6, 7};                // TURN_PIN, FLIP_PIN, ALIGN_PIN
constexpr bool POSITIONAL[MOTOR_COUNT] = {false, false, true};
constexpr int NEUTRAL_US[MOTOR_COUNT] = {1500, 1500, 1500};     // stopped pulse (continuous only)
constexpr int DIRECTION_SIGN[MOTOR_COUNT] = {1, 1, 1};          // -1 reverses dir=1
constexpr int SPEED_OFFSET_US = 150;
constexpr unsigned long NEUTRAL_MS = 350;   // neutral pulse before running and before detaching
constexpr unsigned long RAMP_MS = 250;      // linear speed ramp up and down; 0 disables it
constexpr unsigned long MIN_TURN_MS = 50;
constexpr unsigned long MAX_TURN_MS = 60000;
constexpr unsigned long MAX_FLIP_MS = 20000;   // about two slow revolutions of the flip plate

constexpr uint8_t KILL_PIN = 2;             // NC kill switch to GND (INPUT_PULLUP: HIGH = kill)
constexpr unsigned long KILL_NEUTRAL_MS = 60; // neutral pulses (~3 frames) before a kill detaches
constexpr unsigned long KILL_CLEAR_MS = 100; // switch must read closed this long before RESET works
constexpr unsigned long HOST_TIMEOUT_MS = 1000; // host sends HB every 250 ms
constexpr int FLIP_ADDR = 1;                // EEPROM byte: FLIP_TILTED = plate may be standing
constexpr uint8_t FLIP_TILTED = 0x5A;
constexpr int LATCH_ADDR = 0;               // EEPROM byte: LATCH_ON = kill latched
constexpr uint8_t LATCH_ON = 0xA5;

constexpr uint8_t HOME_DEG = 180;           // arm up: card free (ALIGN_START_DEGREES)
constexpr uint8_t HOLD_DEG = 0;             // arm down: card held (ALIGN_END_DEGREES)
constexpr int HOME_US = 2000;               // pulse written before the first attach (ALIGN_START_US)
constexpr unsigned long ARM_HOME_MS = 700;  // time to reach HOME_US after the first attach
constexpr unsigned long ARM_SETTLE_MS = 500;
constexpr unsigned long MIN_STEP_MS = 5, MAX_STEP_MS = 100;

static_assert(SPEED_OFFSET_US > 0 && SPEED_OFFSET_US <= 500, "SPEED_OFFSET_US must be 1..500");
static_assert(HOME_DEG <= 180 && HOLD_DEG <= 180 && HOME_DEG != HOLD_DEG, "arm angles");

enum class Phase : uint8_t { Idle, Arming, Running, Braking, Settling, Homing, Stepping, Holding };

struct Motion {
  Phase phase = Phase::Idle;
  unsigned long phaseStarted = 0;
  unsigned long runStarted = 0;
  unsigned long runMs = 0;
  unsigned long maxMs = 0;
  unsigned long stepMs = 0;
  long id = 0;
  int dir = 0;
  int brakeFrom = 0;
  uint8_t target = 0;
  bool stoppedByHost = false;
  bool hostLost = false;
};

Servo servos[MOTOR_COUNT];
Motion motions[MOTOR_COUNT];
uint8_t armAngle = HOME_DEG;   // last commanded arm angle
bool armKnown = false;         // false until the first MOVE (boot, after a kill)
bool killLatched = false;
bool flipLevel = true;         // false after a flip that did not end normally
bool killing = false;          // kill sent the neutral pulse; detach pending
unsigned long killStarted = 0;
bool heartbeatOn = false;      // set by the first HB line
unsigned long lastHostMs = 0;
unsigned long killClearSince = 0;
char input[48];
uint8_t inputLength = 0;
bool discardLine = false;

// ----- helpers ----------------------------------------------------------------------------
void enter(Motion& motion, Phase next) {
  motion.phase = next;
  motion.phaseStarted = millis();
}

bool idle(uint8_t motor) { return motions[motor].phase == Phase::Idle; }
bool armHolds() { return armKnown && armAngle == HOLD_DEG && idle(ARM) && servos[ARM].attached(); }
bool armUp() { return idle(ARM) && armKnown && armAngle == HOME_DEG; }  // unknown is not up
bool killInput() { return digitalRead(KILL_PIN) == HIGH; }

void setFlipLevel(bool level) {
  flipLevel = level;
  EEPROM.update(FLIP_ADDR, level ? 0 : FLIP_TILTED);
}

void writeOffset(uint8_t motor, int offset) {
  const int pulse = NEUTRAL_US[motor] + motions[motor].dir * DIRECTION_SIGN[motor] * offset;
  servos[motor].writeMicroseconds(constrain(pulse, 1000, 2000));
}

int rampedOffset(unsigned long elapsed) {
  if (RAMP_MS == 0 || elapsed >= RAMP_MS) return SPEED_OFFSET_US;
  return static_cast<int>(static_cast<long>(SPEED_OFFSET_US) * elapsed / RAMP_MS);
}

bool parseLong(const char* token, long& value) {
  if (token == nullptr || *token == '\0') return false;
  char* end = nullptr;
  value = strtol(token, &end, 10);
  return end != token && *end == '\0';
}

void nak(long id, const __FlashStringHelper* reason) {
  Serial.print(F("NAK "));
  Serial.print(id);
  Serial.print(' ');
  Serial.println(reason);
}

void done(uint8_t motor, const __FlashStringHelper* outcome) {
  Motion& motion = motions[motor];
  Serial.print(F("DONE "));
  Serial.print(motion.id);
  Serial.print(' ');
  Serial.print(motor);
  Serial.print(' ');
  Serial.print(outcome);
  Serial.print(' ');
  Serial.print(motion.runMs);
  if (POSITIONAL[motor]) {
    Serial.print(' ');
    Serial.print(armAngle);
  }
  Serial.println();
  enter(motion, Phase::Idle);
}

const __FlashStringHelper* stopOutcome(const Motion& motion, const __FlashStringHelper* normal) {
  if (motion.hostLost) return F("HOST_LOST");
  return motion.stoppedByHost ? F("STOPPED") : normal;
}

// ----- kill switch ------------------------------------------------------------------------
bool anyAttached() { return servos[0].attached() || servos[1].attached() || servos[2].attached(); }

void kill() {
  // 1) cut every output first (no serial output in between: a full TX buffer would block)
  for (uint8_t motor = 0; motor < MOTOR_COUNT; ++motor) {
    if (POSITIONAL[motor]) servos[motor].detach();
    else if (servos[motor].attached()) servos[motor].writeMicroseconds(NEUTRAL_US[motor]);
  }
  killing = anyAttached();
  killStarted = millis();
  // 2) then report the motions that ended
  for (uint8_t motor = 0; motor < MOTOR_COUNT; ++motor) {
    Motion& motion = motions[motor];
    if (motion.phase != Phase::Idle) {
      if (motion.phase == Phase::Running) motion.runMs = millis() - motion.runStarted;
      done(motor, F("ESTOP"));
    }
  }
  armKnown = false;  // the arm may be pushed anywhere while limp
  if (!killLatched) {
    killLatched = true;
    EEPROM.update(LATCH_ADDR, LATCH_ON);  // survive a board reset until RESET
    Serial.println(F("ESTOP 1"));
  }
}

void finishKill() {
  if (!killing || millis() - killStarted < KILL_NEUTRAL_MS) return;
  for (uint8_t motor = 0; motor < MOTOR_COUNT; ++motor) servos[motor].detach();
  killing = false;
}

void checkKill() {
  if (killInput()) {
    killClearSince = millis();
    if (!killLatched || (!killing && anyAttached())) kill();
  }
  finishKill();
}

void reset() {
  if (killing || killInput() || millis() - killClearSince < KILL_CLEAR_MS) {
    nak(0, F("ESTOP_ACTIVE"));
    return;
  }
  killLatched = false;
  EEPROM.update(LATCH_ADDR, 0);
  Serial.println(F("ESTOP 0"));
}

// ----- commands ---------------------------------------------------------------------------
bool acceptCommon(long id, long motor) {
  if (id < 1 || id > 65535 || motor < 0 || motor >= MOTOR_COUNT) {
    nak(id, F("ARGS"));
    return false;
  }
  if (killLatched) {
    nak(id, F("ESTOP"));
    return false;
  }
  if (!idle(motor)) {
    nak(id, F("BUSY"));
    return false;
  }
  return true;
}

void beginTurn(long id, long motor, long dir, long limitMs) {
  if ((dir != 1 && dir != -1) || limitMs < static_cast<long>(MIN_TURN_MS) ||
      limitMs > static_cast<long>(MAX_TURN_MS)) {
    nak(id, F("ARGS"));
    return;
  }
  if (!acceptCommon(id, motor)) return;
  if (POSITIONAL[motor]) {
    nak(id, F("TYPE"));
    return;
  }
  if (motor == FLIP && !armHolds()) {
    nak(id, F("NOT_HELD"));
    return;
  }
  if (motor == TABLE && !armUp()) {
    nak(id, F("NOT_RELEASED"));
    return;
  }
  if (motor == TABLE && !flipLevel) {
    nak(id, F("FLIP_NOT_LEVEL"));
    return;
  }
  if (motor == FLIP && limitMs > static_cast<long>(MAX_FLIP_MS)) {
    nak(id, F("ARGS"));
    return;
  }
  if (motor == FLIP) setFlipLevel(false);  // until it ends normally
  Motion& motion = motions[motor];
  motion.id = id;
  motion.dir = static_cast<int>(dir);
  motion.maxMs = static_cast<unsigned long>(limitMs);
  motion.runMs = 0;
  motion.stoppedByHost = false;
  motion.hostLost = false;
  servos[motor].writeMicroseconds(NEUTRAL_US[motor]);
  servos[motor].attach(PINS[motor], 1000, 2000);
  enter(motion, Phase::Arming);
  Serial.print(F("ACK "));
  Serial.println(id);
}

void beginMove(long id, long motor, long angle, long stepMs) {
  if (angle < 0 || angle > 180 || stepMs < static_cast<long>(MIN_STEP_MS) ||
      stepMs > static_cast<long>(MAX_STEP_MS)) {
    nak(id, F("ARGS"));
    return;
  }
  if (!acceptCommon(id, motor)) return;
  if (!POSITIONAL[motor]) {
    nak(id, F("TYPE"));
    return;
  }
  if (!idle(TABLE) || !idle(FLIP)) {
    nak(id, F("ARM_BUSY"));  // never move the arm under a turning plate
    return;
  }
  Motion& motion = motions[motor];
  motion.id = id;
  motion.target = static_cast<uint8_t>(angle);
  motion.stepMs = static_cast<unsigned long>(stepMs);
  motion.runMs = 0;
  motion.stoppedByHost = false;
  motion.hostLost = false;
  motion.runStarted = millis();
  if (!servos[motor].attached()) {
    if (!armKnown) armAngle = HOME_DEG;  // home first, as the original sketch did
    // write(angle) maps 0..180 deg onto the 1000..2000 us attach range
    servos[motor].writeMicroseconds(armKnown ? 1000 + 1000L * armAngle / 180 : HOME_US);
    servos[motor].attach(PINS[motor], 1000, 2000);
    armKnown = true;
    enter(motion, Phase::Homing);
  } else {
    enter(motion, Phase::Stepping);
  }
  Serial.print(F("ACK "));
  Serial.println(id);
}

// Returns true when the motion was active and now stops.
bool stopMotion(uint8_t motor) {
  Motion& motion = motions[motor];
  switch (motion.phase) {
    case Phase::Arming:
      motion.stoppedByHost = true;
      servos[motor].writeMicroseconds(NEUTRAL_US[motor]);
      motion.runMs = 0;
      enter(motion, Phase::Settling);
      return true;
    case Phase::Running:
      motion.stoppedByHost = true;
      motion.runMs = millis() - motion.runStarted;
      motion.brakeFrom = rampedOffset(motion.runMs);
      enter(motion, Phase::Braking);
      return true;
    case Phase::Homing:
    case Phase::Stepping:
      motion.stoppedByHost = true;
      motion.runMs = millis() - motion.runStarted;
      enter(motion, Phase::Holding);  // stay where it is, attached
      return true;
    default:
      return false;
  }
}

void handleCommand(char* command) {
  char* name = strtok(command, " ");
  if (name == nullptr) return;
  if (strcmp(name, "PING") == 0) {
    Serial.print(F("READY8 "));
    Serial.print(MOTOR_COUNT);
    Serial.println(killLatched ? F(" ESTOP 1") : F(" ESTOP 0"));
    return;
  }
  if (strcmp(name, "TURN") == 0 || strcmp(name, "MOVE") == 0) {
    long id = 0, motor, a, b;
    const bool idOk = parseLong(strtok(nullptr, " "), id);
    const bool motorOk = parseLong(strtok(nullptr, " "), motor);
    const bool aOk = parseLong(strtok(nullptr, " "), a);
    const bool bOk = parseLong(strtok(nullptr, " "), b);
    if (!idOk || !motorOk || !aOk || !bOk || strtok(nullptr, " ") != nullptr) {
      nak(idOk ? id : 0, F("ARGS"));
      return;
    }
    if (name[0] == 'T') beginTurn(id, motor, a, b);
    else beginMove(id, motor, a, b);
    return;
  }
  if (strcmp(name, "HB") == 0) {
    heartbeatOn = true;  // lastHostMs is already updated by readCommands
    return;
  }
  if (strcmp(name, "STOP") == 0) {
    char* idText = strtok(nullptr, " ");
    if (idText == nullptr) {
      for (uint8_t motor = 0; motor < MOTOR_COUNT; ++motor) stopMotion(motor);
      return;
    }
    long id = 0;
    if (!parseLong(idText, id)) {
      nak(0, F("ARGS"));
      return;
    }
    for (uint8_t motor = 0; motor < MOTOR_COUNT; ++motor) {
      if (!idle(motor) && motions[motor].id == id && stopMotion(motor)) return;
    }
    nak(id, F("NOT_RUNNING"));
    return;
  }
  if (strcmp(name, "ESTOP") == 0) {
    kill();
    return;
  }
  if (strcmp(name, "LEVEL") == 0) {
    if (idle(FLIP)) setFlipLevel(true);
    Serial.println(flipLevel ? F("LEVEL 1") : F("LEVEL 0"));
    return;
  }
  if (strcmp(name, "RESET") == 0) {
    reset();
    return;
  }
  Serial.println(F("ERR_UNKNOWN"));
}

void readCommands() {
  for (uint8_t processed = 0; processed < sizeof(input) && Serial.available(); ++processed) {
    const char character = Serial.read();
    if (character == '\r') continue;
    if (character == '\n') {
      if (!discardLine && inputLength > 0) {
        input[inputLength] = '\0';
        handleCommand(input);
      }
      inputLength = 0;
      discardLine = false;
      lastHostMs = millis();  // any complete line counts as host activity
    } else if (inputLength < sizeof(input) - 1 && !discardLine) {
      input[inputLength++] = character;
    } else {
      discardLine = true;
    }
  }
}

void checkHost() {
  if (!heartbeatOn || millis() - lastHostMs < HOST_TIMEOUT_MS) return;
  for (uint8_t motor = 0; motor < MOTOR_COUNT; ++motor) {
    if (stopMotion(motor)) motions[motor].hostLost = true;
  }
  heartbeatOn = false;  // re-armed by the next HB, so a silent host is not stopped twice
}

// ----- motion state machines ---------------------------------------------------------------
void updateContinuous(uint8_t motor) {
  Motion& motion = motions[motor];
  const unsigned long elapsed = millis() - motion.phaseStarted;
  switch (motion.phase) {
    case Phase::Arming:
      if (elapsed >= NEUTRAL_MS) {
        enter(motion, Phase::Running);
        motion.runStarted = motion.phaseStarted;
        writeOffset(motor, rampedOffset(0));
      }
      break;
    case Phase::Running:
      if (elapsed >= motion.maxMs) {
        motion.runMs = elapsed;
        motion.brakeFrom = rampedOffset(elapsed);
        enter(motion, Phase::Braking);
      } else {
        writeOffset(motor, rampedOffset(elapsed));
      }
      break;
    case Phase::Braking:
      if (RAMP_MS == 0 || elapsed >= RAMP_MS) {
        servos[motor].writeMicroseconds(NEUTRAL_US[motor]);
        enter(motion, Phase::Settling);
      } else {
        writeOffset(motor, static_cast<int>(static_cast<long>(motion.brakeFrom) * (RAMP_MS - elapsed) / RAMP_MS));
      }
      break;
    case Phase::Settling:
      if (elapsed >= NEUTRAL_MS) {
        servos[motor].detach();
        if (motor == FLIP && !motion.hostLost && !motion.stoppedByHost) setFlipLevel(true);
        done(motor, stopOutcome(motion, F("TIMEOUT")));
      }
      break;
    default:
      break;
  }
}

void updateArm(uint8_t motor) {
  Motion& motion = motions[motor];
  const unsigned long elapsed = millis() - motion.phaseStarted;
  switch (motion.phase) {
    case Phase::Homing:
      if (elapsed >= ARM_HOME_MS) enter(motion, Phase::Stepping);
      break;
    case Phase::Stepping:
      if (armAngle == motion.target) {
        enter(motion, Phase::Holding);
      } else if (elapsed >= motion.stepMs) {
        armAngle = armAngle < motion.target ? armAngle + 1 : armAngle - 1;
        servos[motor].write(armAngle);
        enter(motion, Phase::Stepping);
      }
      break;
    case Phase::Holding:
      if (elapsed >= ARM_SETTLE_MS) {
        motion.runMs = millis() - motion.runStarted;
        if (armAngle == HOME_DEG) servos[motor].detach();  // up: no holding torque needed
        done(motor, stopOutcome(motion, F("REACHED")));
      }
      break;
    default:
      break;
  }
}

void setup() {
  pinMode(KILL_PIN, INPUT_PULLUP);
  Serial.begin(115200);
  killClearSince = millis();
  // never start live with the switch pressed, or with a kill that was not RESET before a reboot
  if (killInput() || EEPROM.read(LATCH_ADDR) == LATCH_ON) killLatched = true;
  if (killInput()) EEPROM.update(LATCH_ADDR, LATCH_ON);
  flipLevel = EEPROM.read(FLIP_ADDR) != FLIP_TILTED;  // a reset in the middle of a flip stays tilted
  // tell the host the board restarted: its idea of motions and the arm angle is stale now
  Serial.print(F("BOOT8 "));
  Serial.print(MOTOR_COUNT);
  Serial.println(killLatched ? F(" ESTOP 1") : F(" ESTOP 0"));
}

void loop() {
  checkKill();
  readCommands();
  checkHost();
  checkKill();
  for (uint8_t motor = 0; motor < MOTOR_COUNT; ++motor) {
    if (POSITIONAL[motor]) updateArm(motor);
    else updateContinuous(motor);
  }
}
