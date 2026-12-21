package main

import (
	"bytes"
	"encoding/xml"
	"io"
	"math"
	"regexp"
	"strconv"
	"strings"
)

const (
	diagramSVG           = "http://www.w3.org/2000/svg"
	diagramXLink         = "http://www.w3.org/1999/xlink"
	diagramMaxBytes      = 4 << 20
	diagramMaxTracePaths = 8192 // One path per color in diagram_trace.py.
)

var (
	diagramGlyph  = regexp.MustCompile(`^glyph-[0-9]+-[0-9]+$`)
	diagramColor  = regexp.MustCompile(`^(none|#[0-9a-fA-F]{6}|rgb\([0-9.]+%?, *[0-9.]+%?, *[0-9.]+%?\))$`)
	diagramScalar = regexp.MustCompile(`^[+-]?[0-9]*\.?[0-9]+([eE][+-]?[0-9]+)?%?$`)
	diagramMatrix = regexp.MustCompile(`^matrix\([0-9eE+., -]+\)$`)
	diagramDashes = regexp.MustCompile(`^[0-9eE+., -]+$`)
)

const diagramPathSpace = " \t\n\f\r"

var diagramPathBytes = func() [256]bool {
	// The exporters use ASCII commands, decimal and exponent notation, and separators.
	const alphabet = "MmZzLlHhVvCcSsQqTtAaEe0123456789+.,-" + diagramPathSpace
	var allowed [256]bool
	for i := range len(alphabet) {
		allowed[alphabet[i]] = true
	}
	return allowed
}()

func validDiagramPath(path string) bool {
	path = strings.TrimLeft(path, diagramPathSpace)
	if len(path) < 2 || path[0] != 'M' && path[0] != 'm' {
		return false
	}
	for i := 1; i < len(path); i++ {
		if !diagramPathBytes[path[i]] {
			return false
		}
	}
	return true
}

// Traces use exactly one eight-decimal representation of each nonzero
// partial alpha byte. Opaque paths omit fill-opacity.
var diagramTraceOpacities = func() map[string]int {
	levels := make(map[string]int, 254)
	for alpha := 1; alpha < 255; alpha++ {
		levels[strconv.FormatFloat(float64(alpha)/255, 'f', 8, 64)] = alpha
	}
	return levels
}()

var diagramTraceRGB = regexp.MustCompile(`^rgb\(([0-9]{1,3}\.[0-9]{8})%,([0-9]{1,3}\.[0-9]{8})%,([0-9]{1,3}\.[0-9]{8})%\)$`)

// Translucent inks that lose precision in hex use the exact percentages of
// their premultiplied color bytes. Match the trace exporter's rounding.
func validTraceFill(fill string, alpha int) bool {
	if strings.HasPrefix(fill, "#") {
		return diagramColor.MatchString(fill)
	}
	channels := diagramTraceRGB.FindStringSubmatch(fill)
	if alpha == 0 || channels == nil {
		return false
	}
	for _, channel := range channels[1:] {
		percent, err := strconv.ParseFloat(channel, 64)
		if err != nil || percent > 100 {
			return false
		}
		premultiplied := math.Round(percent * float64(alpha) / 100)
		if strconv.FormatFloat(100*premultiplied/float64(alpha), 'f', 8, 64) != channel {
			return false
		}
	}
	return true
}

// Restrict derivatives to the static shape vocabulary emitted by the trace
// and geometry exporters. The only references are uses of defined glyphs.
func validCatalogDiagram(body []byte, diagram catalogDiagram) bool {
	if len(body) == 0 || len(body) > diagramMaxBytes {
		return false
	}
	decoder := xml.NewDecoder(bytes.NewReader(body))
	glyphs := make(map[string]bool)
	depth, elements := 0, 0
	definitions, visible := false, false
	for {
		token, err := decoder.Token()
		if err == io.EOF {
			return depth == 0 && visible
		}
		if err != nil {
			return false
		}
		switch tag := token.(type) {
		case xml.CharData:
			if len(bytes.TrimSpace(tag)) != 0 {
				return false
			}
		case xml.EndElement:
			depth--
			if tag.Name.Local == "defs" {
				definitions = false
			}
		case xml.StartElement:
			elements++
			if elements > 100000 || depth >= 32 || tag.Name.Space != diagramSVG {
				return false
			}
			attrs := catalogDiagramAttributes(tag)
			if attrs == nil {
				return false
			}
			name := tag.Name.Local
			switch {
			case depth == 0:
				if elements != 1 || name != "svg" || !diagram.validRoot(attrs) {
					return false
				}
			case diagram.Kind == "trace":
				alpha := 0
				if opacity, ok := attrs["fill-opacity"]; ok {
					alpha = diagramTraceOpacities[opacity]
					if alpha == 0 {
						return false
					}
					delete(attrs, "fill-opacity")
				}
				if name != "path" || depth != 1 || elements > diagramMaxTracePaths+1 || len(attrs) != 3 ||
					attrs["fill-rule"] != "evenodd" || !validTraceFill(attrs["fill"], alpha) ||
					!validDiagramPath(attrs["d"]) {
					return false
				}
				visible = true
			case name == "defs":
				if depth != 1 || len(attrs) != 0 {
					return false
				}
				definitions = true
			case name == "use":
				ref, local := strings.CutPrefix(attrs["href"], "#")
				if definitions || !local || !glyphs[ref] || len(attrs) != 3 ||
					!diagramScalar.MatchString(attrs["x"]) || !diagramScalar.MatchString(attrs["y"]) {
					return false
				}
				visible = true
			case name == "g", name == "path", name == "rect":
				if id, ok := attrs["id"]; ok {
					if name != "g" || !definitions || !diagramGlyph.MatchString(id) || glyphs[id] {
						return false
					}
					glyphs[id] = true
					delete(attrs, "id")
				}
				if !validCatalogShape(name, attrs) {
					return false
				}
				if !definitions && name != "g" {
					visible = true
				}
			default:
				return false
			}
			depth++
		default:
			return false
		}
	}
}

func catalogDiagramAttributes(tag xml.StartElement) map[string]string {
	attrs := make(map[string]string, len(tag.Attr))
	xlink := false
	for _, attr := range tag.Attr {
		key := attr.Name.Local
		switch attr.Name.Space {
		case "":
			if key == "href" {
				return nil
			}
		case "xmlns":
			if xlink || key != "xlink" || attr.Value != diagramXLink || tag.Name.Local != "svg" {
				return nil
			}
			xlink = true
			continue
		case diagramXLink:
			if tag.Name.Local != "use" || key != "href" {
				return nil
			}
		default:
			return nil
		}
		if _, duplicate := attrs[key]; duplicate {
			return nil
		}
		attrs[key] = attr.Value
	}
	return attrs
}

func (d catalogDiagram) validRoot(attrs map[string]string) bool {
	width, height := strconv.Itoa(d.Width), strconv.Itoa(d.Height)
	return len(attrs) == 4 && attrs["xmlns"] == diagramSVG && attrs["width"] == width && attrs["height"] == height &&
		attrs["viewBox"] == "0 0 "+width+" "+height
}

func validCatalogShape(name string, attrs map[string]string) bool {
	for key, value := range attrs {
		switch key {
		case "fill", "stroke":
			if !diagramColor.MatchString(value) {
				return false
			}
		case "fill-opacity", "stroke-opacity", "stroke-width", "stroke-miterlimit", "stroke-dashoffset", "x", "y", "width", "height":
			if !diagramScalar.MatchString(value) {
				return false
			}
		case "d":
			if name != "path" || !validDiagramPath(value) {
				return false
			}
		case "transform":
			if !diagramMatrix.MatchString(value) {
				return false
			}
		case "stroke-dasharray":
			if !diagramDashes.MatchString(value) {
				return false
			}
		case "fill-rule":
			if value != "evenodd" && value != "nonzero" {
				return false
			}
		case "stroke-linecap":
			if value != "butt" && value != "round" && value != "square" {
				return false
			}
		case "stroke-linejoin":
			if value != "miter" && value != "round" && value != "bevel" {
				return false
			}
		default:
			return false
		}
	}
	return name != "path" || attrs["d"] != ""
}
