FROM rust:1.100-bookworm AS build
WORKDIR /reader
COPY Cargo.toml Cargo.lock ./
COPY vendor/ vendor/
COPY src/ src/
RUN cargo build --locked --release

FROM gcr.io/distroless/cc-debian12:nonroot
COPY --from=build /reader/target/release/fermata-reader /fermata-reader
USER nonroot:nonroot
ENTRYPOINT ["/fermata-reader"]
