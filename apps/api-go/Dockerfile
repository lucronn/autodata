FROM golang:1.26-bookworm AS build

WORKDIR /src
COPY apps/api-go/go.mod ./apps/api-go/
COPY apps/api-go/go.sum ./apps/api-go/
COPY apps/api-go/*.go ./apps/api-go/
COPY apps/api-go/dashboard ./apps/api-go/dashboard
COPY apps/api-go/workshop ./apps/api-go/workshop
COPY apps/api-go/workshop-admin ./apps/api-go/workshop-admin
COPY apps/api-go/openapi.json apps/api-go/openapi.yaml ./apps/api-go/
COPY apps/api-go/swagger.html ./apps/api-go/
COPY apps/api-go/swagger-ui ./apps/api-go/swagger-ui
COPY packages/contracts/go/go.mod packages/contracts/go/contracts.go ./packages/contracts/go/
WORKDIR /src/apps/api-go
RUN go mod download
RUN CGO_ENABLED=0 go build -trimpath -o /out/autodata-api .

FROM golang:1.26-bookworm
COPY --from=build /out/autodata-api /usr/local/bin/autodata-api
EXPOSE 8080
COPY --chmod=0555 infra/deploy/gce/runtime-entrypoint.sh /usr/local/bin/autodata-runtime-entrypoint
ENTRYPOINT ["/usr/local/bin/autodata-runtime-entrypoint"]
CMD ["/usr/local/bin/autodata-api"]
