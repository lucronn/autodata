package main

import (
	"bytes"
	"context"
	"encoding/xml"
	"errors"
	"io"
	"net/http"
	"os"
	"strings"

	"github.com/minio/minio-go/v7"
	"github.com/minio/minio-go/v7/pkg/credentials"
)

const catalogImageBucketDefault = "autodata-sources"

type catalogImageObjectReader interface {
	ReadImage(context.Context, string) ([]byte, string, error)
}

type minioCatalogImageReader struct {
	client *minio.Client
	bucket string
}

func configuredCatalogImageReader() catalogImageObjectReader {
	endpoint := strings.TrimSpace(os.Getenv("AUTODATA_S3_ENDPOINT"))
	if endpoint == "" {
		return nil
	}
	accessKey := strings.TrimSpace(os.Getenv("AUTODATA_S3_ACCESS_KEY"))
	secretKey := strings.TrimSpace(os.Getenv("AUTODATA_S3_SECRET_KEY"))
	if accessKey == "" || secretKey == "" {
		return nil
	}
	client, err := minio.New(endpoint, &minio.Options{
		Creds:        credentials.NewStaticV4(accessKey, secretKey, ""),
		Secure:       strings.EqualFold(os.Getenv("AUTODATA_S3_SECURE"), "true"),
		BucketLookup: minio.BucketLookupPath,
	})
	if err != nil {
		return nil
	}
	bucket := strings.TrimSpace(os.Getenv("AUTODATA_SOURCE_BUCKET"))
	if bucket == "" {
		bucket = catalogImageBucketDefault
	}
	return &minioCatalogImageReader{client: client, bucket: bucket}
}

func (reader *minioCatalogImageReader) ReadImage(ctx context.Context, key string) ([]byte, string, error) {
	payload, mediaType, err := reader.readObject(ctx, key)
	if err != nil {
		return nil, "", err
	}
	if !validCatalogImageMedia(payload, mediaType) {
		return nil, "", errors.New("catalog image media type is invalid")
	}
	return payload, mediaType, nil
}

// readObject checks the storage key and bounds the payload. Its caller validates the image format.
func (reader *minioCatalogImageReader) readObject(ctx context.Context, key string) ([]byte, string, error) {
	if reader == nil || reader.client == nil || !localCatalogImageKeyPattern.MatchString(key) {
		return nil, "", errors.New("invalid catalog image reference")
	}
	// Core returns the stream and its metadata from the same GET.
	core := minio.Core{Client: reader.client}
	object, info, headers, err := core.GetObject(ctx, reader.bucket, key, minio.GetObjectOptions{})
	if err != nil {
		return nil, "", err
	}
	defer object.Close()
	if info.Size <= 0 || info.Size > catalogImageMaxBytes {
		return nil, "", errors.New("catalog image size is invalid")
	}
	if headers.Get("Content-Range") != "" {
		return nil, "", errors.New("catalog image could not be read")
	}
	// Read one extra byte to detect a body longer than its advertised size.
	var payload bytes.Buffer
	payload.Grow(int(info.Size) + bytes.MinRead)
	n, err := payload.ReadFrom(io.LimitReader(object, info.Size+1))
	if err != nil || n != info.Size {
		return nil, "", errors.New("catalog image could not be read")
	}
	mediaType := strings.ToLower(strings.TrimSpace(strings.Split(info.ContentType, ";")[0]))
	return payload.Bytes(), mediaType, nil
}

// MIME claims are checked against immutable stored bytes. SVG is XML with an
// SVG root, and is always served under the direct-navigation sandbox.
func validCatalogImageMedia(body []byte, media string) bool {
	switch media {
	case "image/png", "image/jpeg", "image/gif", "image/webp":
		return http.DetectContentType(body) == media
	case "image/svg+xml":
		decoder := xml.NewDecoder(bytes.NewReader(body))
		root := false
		depth := 0
		for {
			token, err := decoder.Token()
			if err == io.EOF {
				return root && depth == 0
			}
			if err != nil {
				return false
			}
			switch value := token.(type) {
			case xml.Directive:
				return false
			case xml.StartElement:
				if root && depth == 0 {
					return false
				}
				if !root {
					if value.Name.Local != "svg" || (value.Name.Space != "" && value.Name.Space != "http://www.w3.org/2000/svg") {
						return false
					}
					root = true
				}
				depth++
			case xml.EndElement:
				depth--
			}
		}
	}
	return false
}
