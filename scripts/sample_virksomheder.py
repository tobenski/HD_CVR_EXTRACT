#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
from pathlib import Path
import pandas as pd


def main():
    parser = argparse.ArgumentParser(
        description="Tilfældig udvælgelse af selskaber fra en Excel-fil (simple random sample uden tilbagelægning)."
    )
    parser.add_argument(
        "-i", "--input",
        default="Virksomheder.xlsx",
        help="Input Excel-fil (default: Virksomheder.xlsx)"
    )
    parser.add_argument(
        "-o", "--output",
        default="Virksomheder_sample.xlsx",
        help="Output Excel-fil (default: Virksomheder_sample.xlsx)"
    )
    parser.add_argument(
        "-n", "--sample-size",
        type=int,
        required=True,
        help="Antal rækker/selskaber der skal udvælges (fx 135)"
    )
    parser.add_argument(
        "-s", "--random-state",
        type=int,
        default=None,
        help="Seed for reproducerbarhed (fx 42). Hvis udeladt -> nyt tilfældigt udvalg hver gang."
    )
    parser.add_argument(
        "--sheet-name",
        default="Udvalg",
        help="Navn på faneblad i output (default: Udvalg)"
    )

    args = parser.parse_args()

    input_path = Path(args.input)
    output_path = Path(args.output)

    if args.sample_size <= 0:
        raise ValueError("sample-size skal være > 0")

    # Indlæs data
    df = pd.read_excel(input_path)

    # Sikkerhed hvis sample-size > antal rækker
    n = min(args.sample_size, len(df))

    # Tilfældig udvælgelse (uden tilbagelægning)
    sample_df = df.sample(n=n, random_state=args.random_state).reset_index(drop=True)

    # Gem output
    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        sample_df.to_excel(writer, index=False, sheet_name=args.sheet_name)

    print(f"Færdig! Udvalgt {len(sample_df)} af {len(df)} rækker.")
    print(f"Input:  {input_path.resolve()}")
    print(f"Output: {output_path.resolve()}")
    print(f"random_state: {args.random_state}")


if __name__ == "__main__":
    main()
