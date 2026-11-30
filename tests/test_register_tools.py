"""Unit tests for deterministic hardware register bitfield parsing."""

import pytest

from boardops.tools.register_tools import parse_register_hex


def test_pll_unlock_and_holdover_decoding() -> None:
    # 0x5C = 0b0101_1100
    # bit[0]=0 (PLL1 unlocked), bit[1]=0 (PLL2 unlocked), bit[2]=1 (HOLDOVER),
    # bit[4:3]=11 (3 = NONE_VALID), bit[5]=0 (CAL_OK), bit[6]=1 (DAC_RAIL_LIMIT)
    result = parse_register_hex("TI_LMK04828_PLL_STATUS", "0x5C")
    field_map = {f.name: f for f in result.fields}

    assert result.input_hex == "0x5C"
    assert result.binary_padded == "01011100"
    assert field_map["PLL1_LOCKED"].raw_value == 0
    assert field_map["PLL1_LOCKED"].is_abnormal is True
    assert field_map["PLL2_LOCKED"].raw_value == 0
    assert field_map["HOLDOVER_ACTIVE"].raw_value == 1
    assert field_map["CLKIN_SEL"].raw_value == 3
    assert field_map["CLKIN_SEL"].meaning == "NONE_VALID"
    assert field_map["DAC_RAIL_LIMIT"].raw_value == 1
    assert len(result.anomalies) == 5


def test_fpga_crc_error_and_fallback_decoding() -> None:
    # 0x00000103 -> CRC_ERROR(bit0)=1, FALLBACK(bit1)=1, MODE_PINS(bit10:8)=001(Master SPI),
    # INIT_B(bit12)=0, DONE(bit14)=0
    result = parse_register_hex("XILINX_7SERIES_CONFIG_STAT", "0x00000103")
    field_map = {f.name: f for f in result.fields}

    assert field_map["CRC_ERROR"].raw_value == 1
    assert field_map["CRC_ERROR"].is_abnormal is True
    assert field_map["FALLBACK"].raw_value == 1
    assert field_map["MODE_PINS"].meaning == "Master SPI (001)"
    assert field_map["INIT_B"].is_abnormal is True
    assert field_map["DONE"].is_abnormal is True


def test_invalid_schema_or_overflow_raises() -> None:
    with pytest.raises(ValueError, match="Unknown schema_id"):
        parse_register_hex("NON_EXISTENT", "0x01")

    with pytest.raises(ValueError, match="exceeds 8-bit range"):
        parse_register_hex("TI_LMK04828_PLL_STATUS", "0x1FF")
