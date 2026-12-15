"""Live telemetry from Assetto Corsa's shared memory (Windows only).

Struct layouts follow the AC 1.14 shared memory reference (same layout the
widely used sim_info.py uses). Strings are read as raw UTF-16 so the structs
have the same size on every platform (ctypes.c_wchar is 4 bytes on Linux).
Only the leading part of each page is mapped, so newer AC builds that append
fields stay compatible.
"""

import ctypes
import sys
import time
from ctypes import c_float, c_int32, c_uint16

AC_OFF, AC_REPLAY, AC_LIVE, AC_PAUSE = 0, 1, 2, 3


def _w(n):
    return c_uint16 * n


def wstr(arr):
    chars = []
    for code in arr:
        if code == 0:
            break
        chars.append(chr(code))
    return "".join(chars)


class Physics(ctypes.Structure):
    _pack_ = 4
    _fields_ = [
        ("packetId", c_int32), ("gas", c_float), ("brake", c_float), ("fuel", c_float),
        ("gear", c_int32), ("rpms", c_int32), ("steerAngle", c_float), ("speedKmh", c_float),
        ("velocity", c_float * 3), ("accG", c_float * 3), ("wheelSlip", c_float * 4),
        ("wheelLoad", c_float * 4), ("wheelsPressure", c_float * 4),
        ("wheelAngularSpeed", c_float * 4), ("tyreWear", c_float * 4),
        ("tyreDirtyLevel", c_float * 4), ("tyreCoreTemperature", c_float * 4),
        ("camberRAD", c_float * 4), ("suspensionTravel", c_float * 4), ("drs", c_float),
        ("tc", c_float), ("heading", c_float), ("pitch", c_float), ("roll", c_float),
        ("cgHeight", c_float), ("carDamage", c_float * 5), ("numberOfTyresOut", c_int32),
        ("pitLimiterOn", c_int32), ("abs", c_float), ("kersCharge", c_float),
        ("kersInput", c_float), ("autoShifterOn", c_int32), ("rideHeight", c_float * 2),
        ("turboBoost", c_float), ("ballast", c_float), ("airDensity", c_float),
        ("airTemp", c_float), ("roadTemp", c_float), ("localAngularVel", c_float * 3),
        ("finalFF", c_float), ("performanceMeter", c_float), ("engineBrake", c_int32),
        ("ersRecoveryLevel", c_int32), ("ersPowerLevel", c_int32),
        ("ersHeatCharging", c_int32), ("ersIsCharging", c_int32), ("kersCurrentKJ", c_float),
        ("drsAvailable", c_int32), ("drsEnabled", c_int32), ("brakeTemp", c_float * 4),
        ("clutch", c_float), ("tyreTempI", c_float * 4), ("tyreTempM", c_float * 4),
        ("tyreTempO", c_float * 4), ("isAIControlled", c_int32),
        ("tyreContactPoint", c_float * 12), ("tyreContactNormal", c_float * 12),
        ("tyreContactHeading", c_float * 12), ("brakeBias", c_float),
        ("localVelocity", c_float * 3),
    ]


class Graphics(ctypes.Structure):
    _pack_ = 4
    _fields_ = [
        ("packetId", c_int32), ("status", c_int32), ("session", c_int32),
        ("currentTime", _w(15)), ("lastTime", _w(15)), ("bestTime", _w(15)), ("split", _w(15)),
        ("completedLaps", c_int32), ("position", c_int32), ("iCurrentTime", c_int32),
        ("iLastTime", c_int32), ("iBestTime", c_int32), ("sessionTimeLeft", c_float),
        ("distanceTraveled", c_float), ("isInPit", c_int32), ("currentSectorIndex", c_int32),
        ("lastSectorTime", c_int32), ("numberOfLaps", c_int32), ("tyreCompound", _w(33)),
        ("replayTimeMultiplier", c_float), ("normalizedCarPosition", c_float),
        ("carCoordinates", c_float * 3), ("penaltyTime", c_float), ("flag", c_int32),
        ("idealLineOn", c_int32), ("isInPitLane", c_int32), ("surfaceGrip", c_float),
    ]


class Static(ctypes.Structure):
    _pack_ = 4
    _fields_ = [
        ("smVersion", _w(15)), ("acVersion", _w(15)), ("numberOfSessions", c_int32),
        ("numCars", c_int32), ("carModel", _w(33)), ("track", _w(33)), ("playerName", _w(33)),
        ("playerSurname", _w(33)), ("playerNick", _w(33)), ("sectorCount", c_int32),
        ("maxTorque", c_float), ("maxPower", c_float), ("maxRpm", c_int32), ("maxFuel", c_float),
        ("suspensionMaxTravel", c_float * 4), ("tyreRadius", c_float * 4),
        ("maxTurboBoost", c_float), ("airTemp", c_float), ("roadTemp", c_float),
        ("penaltiesEnabled", c_int32), ("aidFuelRate", c_float), ("aidTireRate", c_float),
        ("aidMechanicalDamage", c_float), ("aidAllowTyreBlankets", c_int32),
        ("aidStability", c_float), ("aidAutoClutch", c_int32), ("aidAutoBlip", c_int32),
        ("hasDRS", c_int32), ("hasERS", c_int32), ("hasKERS", c_int32), ("kersMaxJ", c_float),
        ("engineBrakeSettingsCount", c_int32), ("ersPowerControllerCount", c_int32),
        ("trackSPlineLength", c_float), ("trackConfiguration", _w(33)),
    ]


class Frame:
    """One telemetry sample, in SI units. Built by LiveSource or the simulator."""

    __slots__ = (
        "t", "status", "packet", "speed", "gas", "brake", "gear", "rpm", "vel", "pos",
        "local_vel", "wheel_omega", "tyres_out", "npos", "laps", "in_pit", "lap_ms",
        "last_lap_ms", "car", "track", "layout", "tyre_radius", "acc_g",
        "session", "num_cars", "tyre_core", "steer", "yaw_rate",
    )

    DEFAULTS = {"session": 0, "num_cars": 1, "tyre_core": 80.0, "steer": None, "yaw_rate": None}

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k, self.DEFAULTS.get(k)))


class _Page:
    """Read-only view of a shared memory page that Assetto Corsa created.
    Uses OpenFileMapping, so this app never creates the page itself (creating
    it first with a smaller size could break AC's own mapping)."""

    FILE_MAP_READ = 0x0004

    def __init__(self, name, cls):
        from ctypes import wintypes
        self.cls, self.size = cls, ctypes.sizeof(cls)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        k32.OpenFileMappingW.restype = wintypes.HANDLE
        k32.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                      ctypes.c_size_t]
        k32.MapViewOfFile.restype = ctypes.c_void_p
        k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.k32, self.name = k32, name
        self.handle = self.ptr = None

    def open(self):
        if self.ptr:
            return True
        h = self.k32.OpenFileMappingW(self.FILE_MAP_READ, False, self.name)
        if not h:
            return False
        ptr = self.k32.MapViewOfFile(h, self.FILE_MAP_READ, 0, 0, self.size)
        if not ptr:
            self.k32.CloseHandle(h)
            return False
        self.handle, self.ptr = h, ptr
        return True

    def read(self):
        return self.cls.from_buffer_copy(ctypes.string_at(self.ptr, self.size))

    def close(self):
        if self.ptr:
            self.k32.UnmapViewOfFile(self.ptr)
            self.k32.CloseHandle(self.handle)
            self.handle = self.ptr = None


class LiveSource:
    """Reads the three AC shared memory pages. Requires Windows."""

    def __init__(self):
        if sys.platform != "win32":
            raise RuntimeError("Live mode needs Windows with Assetto Corsa running. Use --sim to try it here.")
        self._pages = {name: _Page("Local\\acpmf_" + name, cls)
                       for name, cls in (("physics", Physics), ("graphics", Graphics), ("static", Static))}
        self._last_packet = None
        self._next_try = 0.0

    def _read(self, name, cls):
        return self._pages[name].read()

    def read(self):
        """Return a new Frame, or None if there's nothing new (or AC isn't running)."""
        if not all(pg.ptr for pg in self._pages.values()):
            now = time.perf_counter()
            if now < self._next_try:
                return None
            self._next_try = now + 1.0
            if not all(pg.open() for pg in self._pages.values()):
                return None
        p = self._read("physics", Physics)
        if p.packetId == self._last_packet:
            return None
        self._last_packet = p.packetId
        g = self._read("graphics", Graphics)
        s = self._read("static", Static)
        return Frame(
            t=time.perf_counter(), status=g.status, packet=p.packetId,
            speed=max(0.0, p.speedKmh / 3.6), gas=p.gas, brake=p.brake, gear=p.gear,
            rpm=p.rpms, vel=tuple(p.velocity), pos=tuple(g.carCoordinates),
            local_vel=tuple(p.localVelocity), wheel_omega=tuple(p.wheelAngularSpeed),
            tyres_out=p.numberOfTyresOut, npos=g.normalizedCarPosition,
            laps=g.completedLaps, in_pit=bool(g.isInPit or g.isInPitLane),
            lap_ms=g.iCurrentTime, last_lap_ms=g.iLastTime, car=wstr(s.carModel),
            track=wstr(s.track), layout=wstr(s.trackConfiguration),
            tyre_radius=tuple(s.tyreRadius), acc_g=tuple(p.accG),
            session=g.session, num_cars=s.numCars, tyre_core=sum(p.tyreCoreTemperature) / 4.0,
            steer=p.steerAngle, yaw_rate=p.localAngularVel[1],
        )

    def peek_status(self):
        """Game status without a new physics packet (None if AC isn't running)."""
        pg = self._pages["graphics"]
        if not pg.ptr:
            return None
        return pg.read().status

    def close(self):
        for pg in self._pages.values():
            pg.close()
