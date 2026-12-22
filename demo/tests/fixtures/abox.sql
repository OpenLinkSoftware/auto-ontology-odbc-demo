SPARQL
prefix odbcdemo: <http://localhost/schemas/odbcdemo/> 
create iri class odbcdemo:customers "http://^{URIQADefaultHost}^/odbcdemo/customers/CustomerID/%U#this" (in _CustomerID varchar not null) . ;
SPARQL
prefix odbcdemo: <http://localhost/schemas/odbcdemo/> 
create iri class odbcdemo:orders "http://^{URIQADefaultHost}^/odbcdemo/orders/OrderID/%d#this" (in _OrderID integer not null) . ;
SPARQL
prefix odbcdemo: <http://localhost/schemas/odbcdemo/> 
create iri class odbcdemo:order_details "http://^{URIQADefaultHost}^/odbcdemo/order_details/OrderID/%d/ProductID/%d#this" (in _OrderID integer not null,in _ProductID integer not null) . ;
SPARQL
prefix odbcdemo: <http://localhost/schemas/odbcdemo/> 
create iri class odbcdemo:products "http://^{URIQADefaultHost}^/odbcdemo/products/ProductID/%d#this" (in _ProductID integer not null) . ;


create view "Demo"."demo"."CustomersCount" as select count (*) as cnt from "Demo"."demo"."Customers"; 
grant select on "Demo"."demo"."CustomersCount" to SPARQL_SELECT; 
create view "Demo"."demo"."OrdersCount" as select count (*) as cnt from "Demo"."demo"."Orders"; 
grant select on "Demo"."demo"."OrdersCount" to SPARQL_SELECT; 
create view "Demo"."demo"."Order_DetailsCount" as select count (*) as cnt from "Demo"."demo"."Order_Details"; 
grant select on "Demo"."demo"."Order_DetailsCount" to SPARQL_SELECT; 
create view "Demo"."demo"."ProductsCount" as select count (*) as cnt from "Demo"."demo"."Products"; 
grant select on "Demo"."demo"."ProductsCount" to SPARQL_SELECT; 
drop view "Demo"."demo"."odbcdemo__Total"; 
CREATE VIEW "Demo"."demo"."odbcdemo__Total" AS SELECT SUM(row_count * col_count) AS cnt FROM (
 SELECT
(SELECT COUNT(*) FROM "Demo"."demo"."Customers") AS row_count,
(SELECT COUNT(*) + 1
FROM DB.DBA.TABLE_COLS
WHERE "TABLE" = 'Demo.demo.Customers'
AND "COLUMN" <> '_IDN') AS col_count from DB.DBA.SYS_IDONLY_ONE 
 UNION ALL 
 SELECT
(SELECT COUNT(*) FROM "Demo"."demo"."Orders") AS row_count,
(SELECT COUNT(*) + 1
FROM DB.DBA.TABLE_COLS
WHERE "TABLE" = 'Demo.demo.Orders'
AND "COLUMN" <> '_IDN') AS col_count from DB.DBA.SYS_IDONLY_ONE 
 UNION ALL 
 SELECT
(SELECT COUNT(*) FROM "Demo"."demo"."Order_Details") AS row_count,
(SELECT COUNT(*) + 1
FROM DB.DBA.TABLE_COLS
WHERE "TABLE" = 'Demo.demo.Order_Details'
AND "COLUMN" <> '_IDN') AS col_count from DB.DBA.SYS_IDONLY_ONE 
 UNION ALL 
 SELECT
(SELECT COUNT(*) FROM "Demo"."demo"."Products") AS row_count,
(SELECT COUNT(*) + 1
FROM DB.DBA.TABLE_COLS
WHERE "TABLE" = 'Demo.demo.Products'
AND "COLUMN" <> '_IDN') AS col_count from DB.DBA.SYS_IDONLY_ONE 
) tdt
; 
grant select on "Demo"."demo"."odbcdemo__Total" to SPARQL_SELECT; 


SPARQL
prefix odbcdemo: <http://localhost/schemas/odbcdemo/> 
prefix odbcdemo-stat: <http://localhost/odbcdemo/stat#> 
prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> 
prefix void: <http://rdfs.org/ns/void#> 
prefix scovo: <http://purl.org/NET/scovo#> 
prefix aowl: <http://bblfish.net/work/atom-owl/2006-06-06/> 
alter quad storage virtrdf:DefaultQuadStorage 
 from "Demo"."demo"."Customers" as customers_s
 from "Demo"."demo"."Orders" as orders_s
 where (^{orders_s.}^."CustomerID" = ^{customers_s.}^."CustomerID") 
 { 
   create odbcdemo:qm-customers as graph iri ("http://^{URIQADefaultHost}^/odbcdemo#")  
    { 
      # Maps from columns of "Demo.demo.Customers"
      odbcdemo:customers (customers_s."CustomerID")  a odbcdemo:Customers ;
      odbcdemo:customerid customers_s."CustomerID" as odbcdemo:demo-customers-customerid ;
      odbcdemo:companyname customers_s."CompanyName" as odbcdemo:demo-customers-companyname ;
      odbcdemo:contactname customers_s."ContactName" as odbcdemo:demo-customers-contactname ;
      odbcdemo:contacttitle customers_s."ContactTitle" as odbcdemo:demo-customers-contacttitle ;
      odbcdemo:address customers_s."Address" as odbcdemo:demo-customers-address ;
      odbcdemo:city customers_s."City" as odbcdemo:demo-customers-city ;
      odbcdemo:region customers_s."Region" as odbcdemo:demo-customers-region ;
      odbcdemo:postalcode customers_s."PostalCode" as odbcdemo:demo-customers-postalcode ;
      odbcdemo:country customers_s."Country" as odbcdemo:demo-customers-country ;
      odbcdemo:countrycode customers_s."CountryCode" as odbcdemo:demo-customers-countrycode ;
      odbcdemo:phone customers_s."Phone" as odbcdemo:demo-customers-phone ;
      odbcdemo:fax customers_s."Fax" as odbcdemo:demo-customers-fax ;
      # Maps from foreign-key relations of "Demo.demo.Customers"
      odbcdemo:customers_of odbcdemo:orders (orders_s."OrderID")  as odbcdemo:customers_of_orders .

    }
 }

;

SPARQL
prefix odbcdemo: <http://localhost/schemas/odbcdemo/> 
prefix odbcdemo-stat: <http://localhost/odbcdemo/stat#> 
prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> 
prefix void: <http://rdfs.org/ns/void#> 
prefix scovo: <http://purl.org/NET/scovo#> 
prefix aowl: <http://bblfish.net/work/atom-owl/2006-06-06/> 
alter quad storage virtrdf:DefaultQuadStorage 
 from "Demo"."demo"."Orders" as orders_s
 from "Demo"."demo"."Customers" as customers_s
 where (^{orders_s.}^."CustomerID" = ^{customers_s.}^."CustomerID") 
 from "Demo"."demo"."Order_Details" as order_details_s
 where (^{order_details_s.}^."OrderID" = ^{orders_s.}^."OrderID") 
 { 
   create odbcdemo:qm-orders as graph iri ("http://^{URIQADefaultHost}^/odbcdemo#")  
    { 
      # Maps from columns of "Demo.demo.Orders"
      odbcdemo:orders (orders_s."OrderID")  a odbcdemo:Orders ;
      odbcdemo:orderid orders_s."OrderID" as odbcdemo:demo-orders-orderid ;
      odbcdemo:customerid orders_s."CustomerID" as odbcdemo:demo-orders-customerid ;
      odbcdemo:employeeid orders_s."EmployeeID" as odbcdemo:demo-orders-employeeid ;
      odbcdemo:orderdate orders_s."OrderDate" as odbcdemo:demo-orders-orderdate ;
      odbcdemo:requireddate orders_s."RequiredDate" as odbcdemo:demo-orders-requireddate ;
      odbcdemo:shippeddate orders_s."ShippedDate" as odbcdemo:demo-orders-shippeddate ;
      odbcdemo:shipvia orders_s."ShipVia" as odbcdemo:demo-orders-shipvia ;
      odbcdemo:freight orders_s."Freight" as odbcdemo:demo-orders-freight ;
      odbcdemo:shipname orders_s."ShipName" as odbcdemo:demo-orders-shipname ;
      odbcdemo:shipaddress orders_s."ShipAddress" as odbcdemo:demo-orders-shipaddress ;
      odbcdemo:shipcity orders_s."ShipCity" as odbcdemo:demo-orders-shipcity ;
      odbcdemo:shipregion orders_s."ShipRegion" as odbcdemo:demo-orders-shipregion ;
      odbcdemo:shippostalcode orders_s."ShipPostalCode" as odbcdemo:demo-orders-shippostalcode ;
      odbcdemo:shipcountry orders_s."ShipCountry" as odbcdemo:demo-orders-shipcountry ;
      odbcdemo:shipcountrycode orders_s."ShipCountryCode" as odbcdemo:demo-orders-shipcountrycode ;
      # Maps from foreign-key relations of "Demo.demo.Orders"
      odbcdemo:has_customers odbcdemo:customers (customers_s."CustomerID")  as odbcdemo:orders_has_customers ;
      odbcdemo:orders_of odbcdemo:order_details (order_details_s."OrderID",order_details_s."ProductID")  as odbcdemo:orders_of_order_details .

    }
 }

;

SPARQL
prefix odbcdemo: <http://localhost/schemas/odbcdemo/> 
prefix odbcdemo-stat: <http://localhost/odbcdemo/stat#> 
prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> 
prefix void: <http://rdfs.org/ns/void#> 
prefix scovo: <http://purl.org/NET/scovo#> 
prefix aowl: <http://bblfish.net/work/atom-owl/2006-06-06/> 
alter quad storage virtrdf:DefaultQuadStorage 
 from "Demo"."demo"."Order_Details" as order_details_s
 from "Demo"."demo"."Orders" as orders_s
 where (^{order_details_s.}^."OrderID" = ^{orders_s.}^."OrderID") 
 from "Demo"."demo"."Products" as products_s
 where (^{order_details_s.}^."ProductID" = ^{products_s.}^."ProductID") 
 { 
   create odbcdemo:qm-order_details as graph iri ("http://^{URIQADefaultHost}^/odbcdemo#")  
    { 
      # Maps from columns of "Demo.demo.Order_Details"
      odbcdemo:order_details (order_details_s."OrderID",order_details_s."ProductID")  a odbcdemo:Order_Details ;
      odbcdemo:orderid order_details_s."OrderID" as odbcdemo:demo-order_details-orderid ;
      odbcdemo:productid order_details_s."ProductID" as odbcdemo:demo-order_details-productid ;
      odbcdemo:unitprice order_details_s."UnitPrice" as odbcdemo:demo-order_details-unitprice ;
      odbcdemo:quantity order_details_s."Quantity" as odbcdemo:demo-order_details-quantity ;
      odbcdemo:discount order_details_s."Discount" as odbcdemo:demo-order_details-discount ;
      # Maps from foreign-key relations of "Demo.demo.Order_Details"
      odbcdemo:has_orders odbcdemo:orders (orders_s."OrderID")  as odbcdemo:order_details_has_orders ;
      odbcdemo:has_products odbcdemo:products (products_s."ProductID")  as odbcdemo:order_details_has_products .

    }
 }

;

SPARQL
prefix odbcdemo: <http://localhost/schemas/odbcdemo/> 
prefix odbcdemo-stat: <http://localhost/odbcdemo/stat#> 
prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> 
prefix void: <http://rdfs.org/ns/void#> 
prefix scovo: <http://purl.org/NET/scovo#> 
prefix aowl: <http://bblfish.net/work/atom-owl/2006-06-06/> 
alter quad storage virtrdf:DefaultQuadStorage 
 from "Demo"."demo"."Products" as products_s
 from "Demo"."demo"."Order_Details" as order_details_s
 where (^{order_details_s.}^."ProductID" = ^{products_s.}^."ProductID") 
 { 
   create odbcdemo:qm-products as graph iri ("http://^{URIQADefaultHost}^/odbcdemo#")  
    { 
      # Maps from columns of "Demo.demo.Products"
      odbcdemo:products (products_s."ProductID")  a odbcdemo:Products ;
      odbcdemo:productid products_s."ProductID" as odbcdemo:demo-products-productid ;
      odbcdemo:productname products_s."ProductName" as odbcdemo:demo-products-productname ;
      odbcdemo:supplierid products_s."SupplierID" as odbcdemo:demo-products-supplierid ;
      odbcdemo:categoryid products_s."CategoryID" as odbcdemo:demo-products-categoryid ;
      odbcdemo:quantityperunit products_s."QuantityPerUnit" as odbcdemo:demo-products-quantityperunit ;
      odbcdemo:unitprice products_s."UnitPrice" as odbcdemo:demo-products-unitprice ;
      odbcdemo:unitsinstock products_s."UnitsInStock" as odbcdemo:demo-products-unitsinstock ;
      odbcdemo:unitsonorder products_s."UnitsOnOrder" as odbcdemo:demo-products-unitsonorder ;
      odbcdemo:reorderlevel products_s."ReorderLevel" as odbcdemo:demo-products-reorderlevel ;
      odbcdemo:discontinued products_s."Discontinued" as odbcdemo:demo-products-discontinued ;
      # Maps from foreign-key relations of "Demo.demo.Products"
      odbcdemo:products_of odbcdemo:order_details (order_details_s."OrderID",order_details_s."ProductID")  as odbcdemo:products_of_order_details .

    }
 }

;

SPARQL
prefix odbcdemo: <http://localhost/schemas/odbcdemo/> 
prefix odbcdemo-stat: <http://localhost/odbcdemo/stat#> 
prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> 
prefix void: <http://rdfs.org/ns/void#> 
prefix scovo: <http://purl.org/NET/scovo#> 
prefix aowl: <http://bblfish.net/work/atom-owl/2006-06-06/> 
alter quad storage virtrdf:DefaultQuadStorage 
 from "Demo"."demo"."CustomersCount" as customerscount_s
 from "Demo"."demo"."OrdersCount" as orderscount_s
 from "Demo"."demo"."Order_DetailsCount" as order_detailscount_s
 from "Demo"."demo"."ProductsCount" as productscount_s
 from "Demo"."demo"."odbcdemo__Total" as odbcdemo__total_s
 { 
   create odbcdemo:qm-VoidStatistics as graph iri ("http://^{URIQADefaultHost}^/odbcdemo#") option (exclusive) 
    { 
      # voID Statistics 
      odbcdemo-stat: a void:Dataset as odbcdemo:dataset-demo ; 
       void:sparqlEndpoint <http://localhost/sparql> as odbcdemo:dataset-sparql-demo ; 
      void:statItem odbcdemo-stat:Stat . 
      odbcdemo-stat:Stat a scovo:Item ; 
       rdf:value odbcdemo__total_s.cnt as odbcdemo:stat-decl-demo ; 
       scovo:dimension void:numOfTriples . 

      odbcdemo-stat: void:statItem odbcdemo-stat:CustomersStat as odbcdemo:statitem-demo-customers . 
      odbcdemo-stat:CustomersStat a scovo:Item as odbcdemo:statitem-decl-demo-customers ; 
      rdf:value customerscount_s.cnt as odbcdemo:statitem-cnt-demo-customers ; 
      scovo:dimension void:numberOfResources as odbcdemo:statitem-type-1-demo-customers ; 
      scovo:dimension odbcdemo:Customers as odbcdemo:statitem-type-2-demo-customers .

      odbcdemo-stat: void:statItem odbcdemo-stat:OrdersStat as odbcdemo:statitem-demo-orders . 
      odbcdemo-stat:OrdersStat a scovo:Item as odbcdemo:statitem-decl-demo-orders ; 
      rdf:value orderscount_s.cnt as odbcdemo:statitem-cnt-demo-orders ; 
      scovo:dimension void:numberOfResources as odbcdemo:statitem-type-1-demo-orders ; 
      scovo:dimension odbcdemo:Orders as odbcdemo:statitem-type-2-demo-orders .

      odbcdemo-stat: void:statItem odbcdemo-stat:Order_DetailsStat as odbcdemo:statitem-demo-order_details . 
      odbcdemo-stat:Order_DetailsStat a scovo:Item as odbcdemo:statitem-decl-demo-order_details ; 
      rdf:value order_detailscount_s.cnt as odbcdemo:statitem-cnt-demo-order_details ; 
      scovo:dimension void:numberOfResources as odbcdemo:statitem-type-1-demo-order_details ; 
      scovo:dimension odbcdemo:Order_Details as odbcdemo:statitem-type-2-demo-order_details .

      odbcdemo-stat: void:statItem odbcdemo-stat:ProductsStat as odbcdemo:statitem-demo-products . 
      odbcdemo-stat:ProductsStat a scovo:Item as odbcdemo:statitem-decl-demo-products ; 
      rdf:value productscount_s.cnt as odbcdemo:statitem-cnt-demo-products ; 
      scovo:dimension void:numberOfResources as odbcdemo:statitem-type-1-demo-products ; 
      scovo:dimension odbcdemo:Products as odbcdemo:statitem-type-2-demo-products .

    }
 }
;

