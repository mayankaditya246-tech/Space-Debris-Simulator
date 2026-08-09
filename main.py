#!/usr/bin/env python3
"""
Orbital Debris Collector

Small PyQt6 game I put together - you're flying a rocket in low Earth
orbit and need to pick up a bunch of space junk before either falling out
of the sky or drifting off into nowhere.

The physics isn't a full simulation or anything, but the important bit is
real: gravity follows the actual inverse-square law (F = GMm/r^2), pulling
you toward Earth harder the closer you are. There's no air up there, so
no drag - thrust just pushes you around, and once you're moving you stay
moving until something else acts on you. Momentum is a pain to deal with,
on purpose.

Controls:
    W/S - fire the main engine forward / reverse (relative to however
          you're currently facing)
    A/D - rotate left / right (RCS thrusters, doesn't cost fuel - real
          spacecraft use reaction wheels for this, not the main tank)
    R   - restart once the run ends
    Esc - bail out

Turning has momentum too, same as everything else here - let go of A/D
and you'll keep spinning until you tap the opposite key to stop yourself.

You lose if you drop to 690 km (burn up on re-entry) or drift past
20,000 km (you lose the signal to your station). Win by grabbing every
piece of debris before that happens.
"""

import sys
import math
import random

from PyQt6.QtWidgets import QApplication, QMainWindow, QWidget
from PyQt6.QtCore import Qt, QTimer, QRectF, QPointF
from PyQt6.QtGui import (
    QPainter, QColor, QFont, QPen, QBrush, QPolygonF, QRadialGradient,
    QLinearGradient,
)

# --- real-world constants (SI units throughout) ---
G = 6.674e-11
M_EARTH = 5.972e24
R_EARTH = 6.371e6          # average radius, close enough for this
GM_EARTH = G * M_EARTH

# --- the rocket itself ---
DRY_MASS = 68_600.0                    # empty tank
FULL_FUEL_MASS = 109_000.0 - DRY_MASS  # so full mass comes out to 109,000 kg
FULL_MASS = DRY_MASS + FULL_FUEL_MASS

# Bumped this way up from my first pass (1.1 MN) - the original number was
# technically "realistic" for a small thruster but it meant you could barely
# out-accelerate gravity, so the game was borderline unplayable. This feels
# much better to fly.
THRUST_FORCE = 7_000_000.0   # newtons, main engine, forward or reverse
FUEL_BURN_RATE = 80.0        # kg/sec, per thruster currently firing

# Rotation is handled by RCS/reaction-wheel-style thrusters, which don't
# touch the main propellant tank - so no fuel cost, just angular momentum
# you have to manage yourself.
ANGULAR_ACCEL = 3.0          # rad/s^2 while A or D is held

# constant push from... solar wind, stray radiation pressure, whatever you
# want to call it. Point is it's a fixed FORCE, not a fixed acceleration,
# so it shoves a nearly-empty ship around more than a full one would be.
BACKGROUND_FORCE_X = 15_000.0   # newtons, always toward +x

# --- world setup ---
START_ALTITUDE = 800_000.0        # 800 km, roughly where the ISS sits
LOWER_BOUND_ALT = 690_000.0       # go below this and you're toast
UPPER_BOUND_ALT = 20_000_000.0    # go above this and you lose contact
CIRCUMFERENCE = 2.0 * math.pi * R_EARTH   # wrap the world around once you circle Earth

NUM_DEBRIS = 12
COLLECT_RADIUS = 3_000.0     # how close counts as "picked up"
DEBRIS_X_SPREAD = 30_000.0
DEBRIS_ALT_SPREAD = 20_000.0

SCALE = 90.0        # meters per pixel on screen
DT = 1.0 / 60.0      # fixed timestep, keeps physics consistent regardless of framerate

WIDTH, HEIGHT = 1000, 750


def wrapped_delta(a, b, period):
    """Shortest distance from b to a going around a circle of size `period`."""
    d = (a - b) % period
    if d > period / 2.0:
        d -= period
    return d


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


class Debris:
    # using __slots__ here mostly out of habit, we spawn a bunch of these
    __slots__ = ("x", "alt", "collected", "shape_seed", "size")

    def __init__(self, x, alt):
        self.x = x
        self.alt = alt
        self.collected = False
        self.shape_seed = random.random()
        self.size = random.uniform(8.0, 16.0)


class GameWidget(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedSize(WIDTH, HEIGHT)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        # stars are just for flavor, generated once and left alone
        self.stars = [
            (random.uniform(0, WIDTH), random.uniform(0, HEIGHT),
             random.uniform(0.6, 2.2), random.uniform(0.3, 1.0))
            for _ in range(180)
        ]

        self.mono_font = QFont("Consolas")
        if not self.mono_font.exactMatch():
            # Consolas isn't everywhere, fall back to something monospace-ish
            self.mono_font = QFont("Courier New")
        self.mono_font.setStyleHint(QFont.StyleHint.Monospace)

        self.keys_down = set()
        self.reset_game()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.game_loop)
        self.timer.start(16)   # close enough to 60fps

    def reset_game(self):
        self.ship_x = 0.0
        self.ship_alt = START_ALTITUDE
        self.vx = 0.0
        self.vy = 0.0
        self.ship_angle = 0.0        # radians, measured from "straight up"
        self.angular_velocity = 0.0  # rad/s, keeps spinning until countered
        self.fuel = FULL_FUEL_MASS
        self.elapsed = 0.0
        self.game_over = False
        self.won = False
        self.end_message = ""

        self.debris = []
        placed = 0
        while placed < NUM_DEBRIS:
            dx = random.uniform(-DEBRIS_X_SPREAD, DEBRIS_X_SPREAD)
            dalt = random.uniform(-DEBRIS_ALT_SPREAD, DEBRIS_ALT_SPREAD)
            if math.hypot(dx, dalt) < 6000.0:
                continue   # too close to spawn, try again
            new_alt = self.ship_alt + dalt
            if new_alt <= LOWER_BOUND_ALT + 20000.0:
                continue
            self.debris.append(Debris((self.ship_x + dx) % CIRCUMFERENCE, new_alt))
            placed += 1

        self.total_debris = NUM_DEBRIS
        self.collected_count = 0

    def mass(self):
        return DRY_MASS + self.fuel

    def game_loop(self):
        if not self.game_over:
            self.step_physics(DT)
        self.update()

    def step_physics(self, dt):
        mass = self.mass()
        ax = 0.0
        ay = 0.0
        active_thrusters = 0

        # rotation - free (reaction wheels, not the propellant tank), and
        # it has the same "accelerate, don't set" feel as everything else.
        # Let go and you keep turning until you fire the opposite side.
        angular_accel = 0.0
        if Qt.Key.Key_A in self.keys_down:
            angular_accel -= ANGULAR_ACCEL
        if Qt.Key.Key_D in self.keys_down:
            angular_accel += ANGULAR_ACCEL
        self.angular_velocity += angular_accel * dt
        self.ship_angle = (self.ship_angle + self.angular_velocity * dt) % (2.0 * math.pi)

        # facing direction, in world (x-right, y-up) coordinates - angle 0
        # points straight up (away from Earth), and increasing angle turns
        # the nose clockwise (toward +x) to match the D = "turn right" feel
        facing_x = math.sin(self.ship_angle)
        facing_y = math.cos(self.ship_angle)

        if self.fuel > 0.0:
            if Qt.Key.Key_W in self.keys_down:
                ax += facing_x * THRUST_FORCE / mass
                ay += facing_y * THRUST_FORCE / mass
                active_thrusters += 1
            if Qt.Key.Key_S in self.keys_down:
                ax -= facing_x * THRUST_FORCE / mass
                ay -= facing_y * THRUST_FORCE / mass
                active_thrusters += 1

        if active_thrusters > 0:
            self.fuel = max(0.0, self.fuel - FUEL_BURN_RATE * active_thrusters * dt)

        # F = GMm/r^2, but acceleration from gravity doesn't actually care
        # about the ship's mass (thanks Galileo) - so no mass term here
        r = R_EARTH + self.ship_alt
        g_accel = GM_EARTH / (r * r)
        ay -= g_accel

        ax += BACKGROUND_FORCE_X / mass   # this one DOES depend on mass, it's a real force

        self.vx += ax * dt
        self.vy += ay * dt

        self.ship_x = (self.ship_x + self.vx * dt) % CIRCUMFERENCE
        self.ship_alt += self.vy * dt

        self.elapsed += dt

        for d in self.debris:
            if d.collected:
                continue
            dx = wrapped_delta(d.x, self.ship_x, CIRCUMFERENCE)
            dalt = d.alt - self.ship_alt
            if math.hypot(dx, dalt) <= COLLECT_RADIUS:
                d.collected = True
                self.collected_count += 1

        # order matters a little here - check the win first so a last-second
        # grab doesn't get overridden by a boundary check on the same frame
        if self.collected_count >= self.total_debris:
            self.game_over = True
            self.won = True
            self.end_message = "ALL DEBRIS COLLECTED - MISSION SUCCESS"
        elif self.ship_alt <= LOWER_BOUND_ALT:
            self.game_over = True
            self.won = False
            self.end_message = "RE-ENTRY - YOUR SHIP BURNED UP"
        elif self.ship_alt >= UPPER_BOUND_ALT:
            self.game_over = True
            self.won = False
            self.end_message = "TELEMETRY LOST - TOO FAR FROM YOUR STATION"

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_R and self.game_over:
            self.reset_game()
            return
        if key == Qt.Key.Key_Escape:
            self.window().close()
            return
        self.keys_down.add(key)

    def keyReleaseEvent(self, event):
        self.keys_down.discard(event.key())

    # --- drawing ---

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        cx, cy = WIDTH / 2.0, HEIGHT * 0.42

        self.draw_space_background(p)
        self.draw_earth(p, cx, cy)
        self.draw_debris(p, cx, cy)
        self.draw_ship(p, cx, cy)
        self.draw_hud(p)
        self.draw_controls_hint(p)

        if self.game_over:
            self.draw_end_overlay(p)

        p.end()

    def draw_space_background(self, p):
        grad = QLinearGradient(0, 0, 0, HEIGHT)
        grad.setColorAt(0.0, QColor(3, 4, 18))
        grad.setColorAt(1.0, QColor(10, 12, 35))
        p.fillRect(self.rect(), QBrush(grad))

        for (sx, sy, size, brightness) in self.stars:
            c = int(150 + brightness * 105)
            p.setBrush(QColor(c, c, c))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QPointF(sx, sy), size, size)

    def draw_earth(self, p, cx, cy):
        # Earth isn't drawn to real scale (it'd either fill the whole screen
        # or vanish entirely depending on altitude) - this is stylized so it
        # looms closer as you approach the crash boundary and shrinks away
        # as you drift toward the upper one. Just a visual cue, not physics.
        alt_frac = clamp(
            (self.ship_alt - LOWER_BOUND_ALT) / (UPPER_BOUND_ALT - LOWER_BOUND_ALT),
            0.0, 1.0,
        )
        earth_radius = 5200.0
        top_gap = 30.0 + alt_frac * 950.0
        earth_center_y = cy + top_gap + earth_radius

        rect = QRectF(cx - earth_radius, earth_center_y - earth_radius,
                       earth_radius * 2, earth_radius * 2)

        grad = QRadialGradient(QPointF(cx, cy + top_gap), earth_radius * 1.1)
        grad.setColorAt(0.0, QColor(90, 170, 250))
        grad.setColorAt(0.45, QColor(40, 110, 200))
        grad.setColorAt(0.75, QColor(25, 70, 60))
        grad.setColorAt(1.0, QColor(8, 20, 15))
        p.setBrush(QBrush(grad))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(rect)

        glow_pen = QPen(QColor(120, 190, 255, 140))
        glow_pen.setWidth(6)
        p.setPen(glow_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(rect.adjusted(-4, -4, 4, 4))

    def draw_ship(self, p, cx, cy):
        p.save()
        p.translate(cx, cy)
        # everything below is drawn "nose up" in local space - rotating the
        # painter here means the hull, flames and RCS puffs all turn together
        p.rotate(math.degrees(self.ship_angle))

        flame_brush = QBrush(QColor(255, 170, 40, 230))
        rcs_brush = QBrush(QColor(120, 200, 255, 220))
        p.setPen(Qt.PenStyle.NoPen)
        flame_len = 16 + random.uniform(0, 6)   # a little flicker

        # main engine - exhaust fires out the tail, push comes from the front
        if Qt.Key.Key_W in self.keys_down and self.fuel > 0:
            p.setBrush(flame_brush)
            p.drawPolygon(QPolygonF([QPointF(-6, 12), QPointF(6, 12), QPointF(0, 12 + flame_len)]))

        # reverse thrust - fires out the nose instead
        if Qt.Key.Key_S in self.keys_down and self.fuel > 0:
            p.setBrush(flame_brush)
            p.drawPolygon(QPolygonF([QPointF(-6, -12), QPointF(6, -12), QPointF(0, -12 - flame_len)]))

        # RCS puffs - a little thruster couple firing on opposite corners to
        # spin the ship in place, no main-tank fuel involved
        if Qt.Key.Key_D in self.keys_down:
            p.setBrush(rcs_brush)
            p.drawEllipse(QPointF(8, -10), 2.6, 2.6)
            p.drawEllipse(QPointF(-8, 10), 2.6, 2.6)
        if Qt.Key.Key_A in self.keys_down:
            p.setBrush(rcs_brush)
            p.drawEllipse(QPointF(-8, -10), 2.6, 2.6)
            p.drawEllipse(QPointF(8, 10), 2.6, 2.6)

        hull = QPolygonF([
            QPointF(0, -18), QPointF(9, 6), QPointF(5, 14),
            QPointF(-5, 14), QPointF(-9, 6),
        ])
        p.setBrush(QColor(225, 230, 238))
        p.setPen(QPen(QColor(120, 130, 150), 1.5))
        p.drawPolygon(hull)

        p.setBrush(QColor(90, 170, 235))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(0, -3), 3.5, 3.5)

        p.restore()

    def draw_debris(self, p, cx, cy):
        # skip anything that's off-screen, no point drawing it
        half_w = (WIDTH / 2.0) * SCALE + 4000
        half_h = (HEIGHT / 2.0) * SCALE + 4000

        p.setPen(QPen(QColor(160, 150, 140), 1.2))
        for d in self.debris:
            if d.collected:
                continue
            dx = wrapped_delta(d.x, self.ship_x, CIRCUMFERENCE)
            dalt = d.alt - self.ship_alt
            if abs(dx) > half_w or abs(dalt) > half_h:
                continue

            sx = cx + dx / SCALE
            sy = cy - dalt / SCALE

            p.save()
            p.translate(sx, sy)
            rot = (d.shape_seed * 360.0 + self.elapsed * 12.0) % 360.0
            p.rotate(rot)

            s = d.size
            poly = QPolygonF([
                QPointF(s * math.cos(a), s * (0.6 + 0.4 * ((i * 37) % 5) / 5)
                        * math.sin(a))
                for i, a in enumerate([k * math.pi / 3 for k in range(6)])
            ])
            p.setBrush(QColor(140, 130, 120))
            p.drawPolygon(poly)
            p.restore()

    def draw_hud(self, p):
        margin = 14
        box_w, box_h = 280, 190
        box_x = WIDTH - box_w - margin
        box_y = margin

        p.setBrush(QColor(10, 14, 30, 190))
        p.setPen(QPen(QColor(90, 140, 200, 200), 1.5))
        p.drawRoundedRect(QRectF(box_x, box_y, box_w, box_h), 10, 10)

        p.setFont(QFont(self.mono_font.family(), 11))

        alt_km = self.ship_alt / 1000.0
        near_danger = (self.ship_alt <= LOWER_BOUND_ALT + 80_000.0 or
                       self.ship_alt >= UPPER_BOUND_ALT - 800_000.0)
        alt_color = QColor(255, 90, 90) if near_danger else QColor(230, 235, 245)

        fuel_pct = 100.0 * self.fuel / FULL_FUEL_MASS
        fuel_color = QColor(255, 90, 90) if fuel_pct < 15 else QColor(230, 235, 245)

        minutes = int(self.elapsed // 60)
        seconds = int(self.elapsed % 60)
        heading_deg = math.degrees(self.ship_angle) % 360.0

        lines = [
            (f"DEBRIS:   {self.collected_count} / {self.total_debris}", QColor(230, 235, 245)),
            (f"FUEL:     {self.fuel:,.0f} kg ({fuel_pct:4.1f}%)", fuel_color),
            (f"TIME:     {minutes:02d}:{seconds:02d}", QColor(230, 235, 245)),
            (f"ALTITUDE: {alt_km:9,.2f} km", alt_color),
            (f"VEL X:    {self.vx:8.2f} m/s", QColor(230, 235, 245)),
            (f"VEL Y:    {self.vy:8.2f} m/s", QColor(230, 235, 245)),
            (f"HEADING:  {heading_deg:6.1f} deg", QColor(230, 235, 245)),
        ]

        ty = box_y + 26
        for text, color in lines:
            p.setPen(color)
            p.drawText(QRectF(box_x + 14, ty, box_w - 28, 20),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
            ty += 24

    def draw_controls_hint(self, p):
        p.setFont(QFont(self.mono_font.family(), 10))
        p.setPen(QColor(180, 190, 210, 190))
        hint = "W/S: forward/reverse thrust   A/D: rotate left/right   Esc: quit"
        p.drawText(QRectF(14, HEIGHT - 30, WIDTH - 28, 20),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, hint)

    def draw_end_overlay(self, p):
        p.fillRect(self.rect(), QColor(0, 0, 0, 165))

        p.setFont(QFont(self.mono_font.family(), 26, QFont.Weight.Bold))
        color = QColor(120, 255, 160) if self.won else QColor(255, 100, 100)
        p.setPen(color)
        p.drawText(QRectF(0, HEIGHT / 2 - 70, WIDTH, 50),
                   Qt.AlignmentFlag.AlignCenter, self.end_message)

        p.setFont(QFont(self.mono_font.family(), 13))
        p.setPen(QColor(220, 225, 235))
        stats = (f"Debris collected: {self.collected_count}/{self.total_debris}   "
                 f"Time: {int(self.elapsed // 60):02d}:{int(self.elapsed % 60):02d}   "
                 f"Fuel left: {self.fuel:,.0f} kg")
        p.drawText(QRectF(0, HEIGHT / 2 - 15, WIDTH, 30),
                   Qt.AlignmentFlag.AlignCenter, stats)

        p.setFont(QFont(self.mono_font.family(), 12))
        p.setPen(QColor(180, 190, 210))
        p.drawText(QRectF(0, HEIGHT / 2 + 25, WIDTH, 30),
                   Qt.AlignmentFlag.AlignCenter, "Press R to restart")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Orbital Debris Collector")
        self.game = GameWidget()
        self.setCentralWidget(self.game)
        self.setFixedSize(WIDTH, HEIGHT)


def main():
    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()