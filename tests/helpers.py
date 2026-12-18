from array import array

from dap_scope.acquisition import Channel, Sample


def make_channels(*kinds: str) -> tuple[Channel, ...]:
    return tuple(Channel(f"ch{index}", 0x20000000 + index * 4, kind)
                 for index, kind in enumerate(kinds))


def pack_columns(samples, channels):
    """Pack Sample rows into the columnar byte layout accepted by append_columns."""
    sequences = array("q", (sample.sequence for sample in samples))
    times = array("q", (sample.time_us for sample in samples))
    read_us = array("q", (sample.read_us for sample in samples))
    missed = array("q", (sample.missed_before for sample in samples))
    columns = []
    for index, channel in enumerate(channels):
        typecode = "d" if channel.kind == "f32" else "q"
        columns.append(array(typecode, (sample.values[index] for sample in samples)))
    return (
        sequences.tobytes(),
        times.tobytes(),
        read_us.tobytes(),
        missed.tobytes(),
        tuple(column.tobytes() for column in columns),
    )


def make_samples(count: int, *, start_time: int = 0, step: int = 1000,
                 channels: tuple[Channel, ...] = ()):
    samples = []
    for index in range(count):
        values = tuple(
            float(index + channel_index) / 2 if channel.kind == "f32"
            else index * 10 + channel_index
            for channel_index, channel in enumerate(channels)
        )
        samples.append(Sample(index + 1, start_time + index * step, 10 + index, 0, values))
    return tuple(samples)
