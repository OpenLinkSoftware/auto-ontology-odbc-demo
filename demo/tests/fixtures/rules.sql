DB.DBA.URLREWRITE_CREATE_REGEX_RULE (
'odbcdemo_rule2',
1,
'(/[^#]*)',
vector('path'),
1,
'/sparql?query=DESCRIBE+%%3Chttp%%3A//^{URIQADefaultHost}^%U%%23this%%3E+FROM+%%3Chttp%%3A//^{URIQADefaultHost}^/odbcdemo%%23%%3E&format=%U',
vector('path', '*accept*'),
null,
'(text/rdf.n3)|(application/rdf.xml)|(text/n3)|(application/json)|(text/turtle)',
2,
null
);
DB.DBA.URLREWRITE_CREATE_REGEX_RULE (
'odbcdemo_rule4',
1,
'/odbcdemo/stat([^#]*)',
vector('path'),
1,
'/sparql?query=DESCRIBE+%%3Chttp%%3A//^{URIQADefaultHost}^/odbcdemo/stat%%23%%3E+%%3Fo+FROM+%%3Chttp%%3A//^{URIQADefaultHost}^/odbcdemo%%23%%3E+WHERE+{+%%3Chttp%%3A//^{URIQADefaultHost}^/odbcdemo/stat%%23%%3E+%%3Fp+%%3Fo+}&format=%U',
vector('*accept*'),
null,
'(text/rdf.n3)|(application/rdf.xml)|(text/n3)|(application/json)|(text/turtle)',
2,
null
);
DB.DBA.URLREWRITE_CREATE_REGEX_RULE (
'odbcdemo_rule6',
1,
'/odbcdemo/objects/([^#]*)',
vector('path'),
1,
'/sparql?query=DESCRIBE+%%3Chttp%%3A//^{URIQADefaultHost}^/odbcdemo/objects/%U%%3E+FROM+%%3Chttp%%3A//^{URIQADefaultHost}^/odbcdemo%%23%%3E&format=%U',
vector('path', '*accept*'),
null,
'(text/rdf.n3)|(application/rdf.xml)|(text/n3)|(application/json)|(text/turtle)',
2,
null
);
DB.DBA.URLREWRITE_CREATE_REGEX_RULE (
'odbcdemo_rule1',
1,
'([^#]*)',
vector('path'),
1,
'/describe/?url=http%%3A//^{URIQADefaultHost}^%U%%23this&graph=http%%3A//^{URIQADefaultHost}^/odbcdemo%%23&distinct=0',
vector('path'),
null,
null,
2,
303
);
DB.DBA.URLREWRITE_CREATE_REGEX_RULE (
'odbcdemo_rule7',
1,
'/odbcdemo/stat([^#]*)',
vector('path'),
1,
'/describe/?url=http%%3A//^{URIQADefaultHost}^/odbcdemo/stat%%23&graph=http%%3A//^{URIQADefaultHost}^/odbcdemo%%23',
vector('path'),
null,
null,
2,
303
);
DB.DBA.URLREWRITE_CREATE_REGEX_RULE (
'odbcdemo_rule5',
1,
'/odbcdemo/objects/(.*)',
vector('path'),
1,
'/services/rdf/object.binary?path=%%2Fodbcdemo%%2Fobjects%%2F%U&accept=%U',
vector('path', '*accept*'),
null,
null,
2,
null
);
DB.DBA.URLREWRITE_CREATE_RULELIST ( 'odbcdemo_rule_list1', 1, vector ( 'odbcdemo_rule1', 'odbcdemo_rule7', 'odbcdemo_rule5', 'odbcdemo_rule2', 'odbcdemo_rule4', 'odbcdemo_rule6'));
DB.DBA.VHOST_REMOVE (lpath=>'/odbcdemo');
DB.DBA.VHOST_DEFINE (lpath=>'/odbcdemo', ppath=>'/', vsp_user=>'dba', is_dav=>0,
is_brws=>0, opts=>vector ('url_rewrite', 'odbcdemo_rule_list1')
);DB.DBA.URLREWRITE_CREATE_REGEX_RULE (
'odbcdemo_owl_rule2',
1,
'(/[^#]*)',
vector('path'),
1,
'/sparql?query=DESCRIBE+%%3Chttp%%3A//^{URIQADefaultHost}^%U%%3E+FROM+%%3Chttp%%3A//^{URIQADefaultHost}^/schemas/odbcdemo%%23%%3E&format=%U',
vector('path', '*accept*'),
null,
'(text/rdf.n3)|(application/rdf.xml)|(text/n3)|(application/json)|(text/turtle)',
2,
null
);
DB.DBA.URLREWRITE_CREATE_REGEX_RULE (
'odbcdemo_owl_rule1',
1,
'([^#]*)',
vector('path'),
1,
'/describe/?url=http://^{URIQADefaultHost}^%U',
vector('path'),
null,
null,
2,
303
);
DB.DBA.URLREWRITE_CREATE_RULELIST ( 'odbcdemo_owl_rule_list1', 1, vector ( 'odbcdemo_owl_rule1', 'odbcdemo_owl_rule2'));
DB.DBA.VHOST_REMOVE (lpath=>'/schemas/odbcdemo');
DB.DBA.VHOST_DEFINE (lpath=>'/schemas/odbcdemo', ppath=>'/', vsp_user=>'dba', is_dav=>0,
is_brws=>0, opts=>vector ('url_rewrite', 'odbcdemo_owl_rule_list1')
);