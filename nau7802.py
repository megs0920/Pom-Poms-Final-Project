"""
Standalone I2C driver module for the Nuvoton NAU7802 24-bit Bridge ADC
Designed for Raspberry Pi using smbus2.
"""

import time
from smbus2 import SMBus


class NAU7802:
    # Default 7-bit I2C address
    DEFAULT_ADDRESS = 0x2A

    # Register Map
    REG_PU_CTRL = 0x00
    REG_CTRL1 = 0x01
    REG_CTRL2 = 0x02
    REG_ADCO_B2 = 0x12
    REG_ADC = 0x15
    REG_PGA = 0x1B
    REG_PGA_PWR = 0x1C
    REG_DEVICE_REV = 0x1F

    # PU_CTRL (0x00) bits
    PU_CTRL_RR = 1 << 0     # Register Reset
    PU_CTRL_PUD = 1 << 1    # Power Up Digital
    PU_CTRL_PUA = 1 << 2    # Power Up Analog
    PU_CTRL_PUR = 1 << 3    # Power Up Ready (read-only)
    PU_CTRL_CS = 1 << 4     # Cycle Start
    PU_CTRL_CR = 1 << 5     # Cycle Ready (read-only)
    PU_CTRL_AVDDS = 1 << 7  # 1 = Internal LDO, 0 = External AVDD

    # CTRL2 (0x02) bits
    CTRL2_CALS = 1 << 2       # Calibration Start / Busy
    CTRL2_CAL_ERROR = 1 << 3  # Calibration Error Flag
    CTRL2_CHS = 1 << 7        # Channel Select (0 = Ch1, 1 = Ch2)

    # PGA_PWR (0x1C) bits
    PGA_PWR_CAP_EN = 1 << 7   # Enable external decoupling cap on VIN2

    # Lookup tables for CTRL1 and CTRL2 bitfields
    GAIN_MAP = {1: 0, 2: 1, 4: 2, 8: 3, 16: 4, 32: 5, 64: 6, 128: 7}
    LDO_MAP = {4.5: 0, 4.2: 1, 3.9: 2, 3.6: 3, 3.3: 4, 3.0: 5, 2.7: 6, 2.4: 7}
    RATE_MAP = {10: 0, 20: 1, 40: 2, 80: 3, 320: 7}

    def __init__(
        self,
        bus_num: int = 1,
        address: int = DEFAULT_ADDRESS,
        gain: int = 128,
        sample_rate: int = 10,
        ldo_voltage: float = 3.0,
    ):
        self.address = address
        self.bus = SMBus(bus_num)
        self.zero_offset = 0.0
        self.calibration_factor = 1.0

        self.begin(gain=gain, sample_rate=sample_rate, ldo_voltage=ldo_voltage)

    def _read_reg(self, reg: int) -> int:
        return self.bus.read_byte_data(self.address, reg)

    def _write_reg(self, reg: int, value: int) -> None:
        self.bus.write_byte_data(self.address, reg, value & 0xFF)

    def begin(
        self, gain: int = 128, sample_rate: int = 10, ldo_voltage: float = 3.0
    ) -> None:
        """Reset, power up, configure, and calibrate the NAU7802."""
        # 1. Reset all registers
        self._write_reg(self.REG_PU_CTRL, self.PU_CTRL_RR)
        time.sleep(0.002)
        self._write_reg(self.REG_PU_CTRL, self.PU_CTRL_PUD)

        # 2. Power up analog circuitry and select internal LDO
        self._write_reg(
            self.REG_PU_CTRL,
            self.PU_CTRL_PUD | self.PU_CTRL_PUA | self.PU_CTRL_AVDDS,
        )

        # 3. Wait for Power-Up Ready (PUR) flag
        deadline = time.monotonic() + 0.25
        while not (self._read_reg(self.REG_PU_CTRL) & self.PU_CTRL_PUR):
            if time.monotonic() > deadline:
                raise TimeoutError("NAU7802 failed to power up (PUR timeout).")
            time.sleep(0.005)

        # 4. Configure LDO voltage, PGA gain, and sample rate
        # Note: 3.0V LDO is ideal when powering the board from Raspberry Pi 3.3V
        self.set_ldo_voltage(ldo_voltage)
        self.set_gain(gain)
        self.set_sample_rate(sample_rate)

        # 5. Recommended AFE noise-reduction settings (disable chopper clock, enable PGA cap)
        self._write_reg(self.REG_ADC, 0x30)
        pga_pwr = self._read_reg(self.REG_PGA_PWR)
        self._write_reg(self.REG_PGA_PWR, pga_pwr | self.PGA_PWR_CAP_EN)

        # 6. Start conversions and flush initial unstable samples
        pu = self._read_reg(self.REG_PU_CTRL)
        self._write_reg(self.REG_PU_CTRL, pu | self.PU_CTRL_CS)
        for _ in range(5):
            self.read_raw()

        # 7. Run internal analog front-end offset calibration
        self.calibrate(mode=0)

    def set_gain(self, gain: int) -> None:
        """Set PGA gain: 1, 2, 4, 8, 16, 32, 64, or 128."""
        if gain not in self.GAIN_MAP:
            raise ValueError(f"Invalid gain {gain}. Choose from {list(self.GAIN_MAP)}")
        ctrl1 = self._read_reg(self.REG_CTRL1) & ~0x07
        self._write_reg(self.REG_CTRL1, ctrl1 | self.GAIN_MAP[gain])

    def set_ldo_voltage(self, voltage: float) -> None:
        """Set excitation LDO voltage: 2.4, 2.7, 3.0, 3.3, 3.6, 3.9, 4.2, or 4.5 V."""
        if voltage not in self.LDO_MAP:
            raise ValueError(f"Invalid LDO {voltage}V. Choose from {list(self.LDO_MAP)}")
        ctrl1 = self._read_reg(self.REG_CTRL1) & ~(0x07 << 3)
        self._write_reg(self.REG_CTRL1, ctrl1 | (self.LDO_MAP[voltage] << 3))

    def set_sample_rate(self, rate: int) -> None:
        """Set ADC output rate in SPS: 10, 20, 40, 80, or 320."""
        if rate not in self.RATE_MAP:
            raise ValueError(f"Invalid rate {rate}. Choose from {list(self.RATE_MAP)}")
        ctrl2 = self._read_reg(self.REG_CTRL2) & ~(0x07 << 4)
        self._write_reg(self.REG_CTRL2, ctrl2 | (self.RATE_MAP[rate] << 4))

    def set_channel(self, channel: int) -> None:
        """Select input channel: 1 (VIN1/A) or 2 (VIN2/B)."""
        if channel not in (1, 2):
            raise ValueError("Channel must be 1 or 2.")
        ctrl2 = self._read_reg(self.REG_CTRL2) & ~self.CTRL2_CHS
        if channel == 2:
            ctrl2 |= self.CTRL2_CHS
        self._write_reg(self.REG_CTRL2, ctrl2)
        self.calibrate(mode=0)

    def calibrate(self, mode: int = 0) -> None:
        """
        Trigger AFE calibration:
          0 = Internal offset (default)
          2 = External/system offset
          3 = External/system gain
        """
        if mode not in (0, 2, 3):
            raise ValueError("Calibration mode must be 0, 2, or 3.")
        ctrl2 = (self._read_reg(self.REG_CTRL2) & ~0x03) | mode | self.CTRL2_CALS
        self._write_reg(self.REG_CTRL2, ctrl2)

        deadline = time.monotonic() + 1.0
        while self._read_reg(self.REG_CTRL2) & self.CTRL2_CALS:
            if time.monotonic() > deadline:
                raise TimeoutError("NAU7802 calibration timed out.")
            time.sleep(0.01)

        if self._read_reg(self.REG_CTRL2) & self.CTRL2_CAL_ERROR:
            raise RuntimeError("NAU7802 calibration reported an error.")

    def available(self) -> bool:
        """Return True if a new 24-bit conversion is ready to read."""
        return bool(self._read_reg(self.REG_PU_CTRL) & self.PU_CTRL_CR)

    def read_raw(self, timeout: float = 0.5) -> int:
        """Wait for data ready and return a signed 24-bit integer reading."""
        deadline = time.monotonic() + timeout
        while not self.available():
            if time.monotonic() > deadline:
                raise TimeoutError("Timed out waiting for ADC conversion.")
            time.sleep(0.001)

        data = self.bus.read_i2c_block_data(self.address, self.REG_ADCO_B2, 3)
        raw = (data[0] << 16) | (data[1] << 8) | data[2]
        # Sign-extend 24-bit two's complement to Python int
        if raw & 0x800000:
            raw -= 0x1000000
        return raw

    def read_average(self, samples: int = 10) -> float:
        """Return the mean of `samples` consecutive raw ADC readings."""
        total = 0
        for _ in range(samples):
            total += self.read_raw()
        return total / samples

    def tare(self, samples: int = 16) -> float:
        """Record the current unloaded reading as the zero offset."""
        self.zero_offset = self.read_average(samples=samples)
        return self.zero_offset

    def set_calibration_factor(self, factor: float) -> None:
        """Set raw-counts-per-unit scale factor (e.g., counts per gram or kg)."""
        if factor == 0:
            raise ValueError("Calibration factor cannot be zero.")
        self.calibration_factor = factor

    def get_weight(self, samples: int = 5) -> float:
        """Return calibrated load value relative to the last tare()."""
        avg = self.read_average(samples=samples)
        return (avg - self.zero_offset) / self.calibration_factor

    def close(self) -> None:
        self.bus.close()


if __name__ == "__main__":
    # Quick standalone test: run `python3 nau7802.py`
    adc = NAU7802(bus_num=1, gain=128, sample_rate=10, ldo_voltage=3.0)
    print("Taring... keep the table unloaded.")
    offset = adc.tare(samples=16)
    print(f"Zero offset: {offset:.1f}")

    # Replace 1.0 with (raw_reading_with_known_weight - offset) / known_weight
    adc.set_calibration_factor(1.0)

    try:
        while True:
            raw = adc.read_raw()
            val = adc.get_weight(samples=3)
            print(f"Raw: {raw:9d} | Calibrated: {val:10.2f}")
            time.sleep(0.2)
    except KeyboardInterrupt:
        adc.close()